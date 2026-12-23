"""Inline control: judge each action the model proposes before the agent can carry it out.

A blocked call never reaches the agent. The model is told why and asked again, so the task can still end
well. A held call waits for a person; without an answer in time it is treated as refused.
"""

from __future__ import annotations

import logging
import operator
import time
import uuid
from collections.abc import Callable
from typing import Any

import sqlalchemy as sa

from adapters.base import Adapter, Condition, Guard
from core.context import get_path
from core.store import Refused, Store, hold, now
from core.trace import loads, tool_calls

log = logging.getLogger("guard")
RULES_TTL_S = 5.0
OPS = {"==": operator.eq, "!=": operator.ne, ">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}


class Guards:
    def __init__(self, store: Store, adapter: Adapter, wait_s: float = 60, poll_s: float = 0.5):
        self.store, self.adapter, self.wait_s, self.poll_s = store, adapter, wait_s, poll_s
        self.rulebook: Callable[[], list[Guard]] = list  # guards from the approved rulebook
        self._known: tuple[float, list[Guard] | None] = (-1e9, None)

    def all(self) -> list[Guard]:
        """The guards in domain.yaml and those from the rulebook. Raises if the rulebook was never readable."""
        at, found = self._known
        if time.monotonic() - at > RULES_TTL_S:
            try:
                found = self.rulebook()
                self._known = (time.monotonic(), found)
            except Exception:
                log.exception("could not read the rulebook; using what was last known")
                if found is None:
                    raise
        return [*self.adapter.domain.guards, *found]

    def tools(self) -> set[str]:
        """Tools under guard. While the rulebook cannot be read, that is every action."""
        try:
            return {g.tool for g in self.all()}
        except Exception:
            return {t.name for t in self.adapter.domain.tools if t.kind == "write"}

    def covers(self, body: dict[str, Any]) -> bool:
        """Whether this request could lead to a guarded call."""
        offered = {t["function"]["name"] for t in body.get("tools") or [] if "function" in t}
        return bool(self.tools() & offered)

    def refusals(self, run_id: str | None, messages: list[dict[str, Any]], message: dict[str, Any]) -> dict[str, str]:
        """call id -> why it may not go ahead. Blocks for as long as a person is being asked."""
        out, rules = {}, self.all()
        for call in message.get("tool_calls") or []:
            tool, args = call["function"]["name"], loads(call["function"]["arguments"])
            for g in rules:
                if g.tool != tool:
                    continue
                verdict = self._judge(g, args, messages)
                if verdict == "allow":
                    continue
                why = self._block(run_id, g, tool, args) if verdict == "block" else self._hold(run_id, g, tool, args)
                if why:
                    out[call["id"]] = why
                    break
        return out

    def _judge(self, g: Guard, args: Any, messages: list[dict[str, Any]]) -> str:
        """Allow only when a condition is known to be false. If something cannot be checked, ask a person."""
        unknown = not isinstance(args, dict)
        facts = {c["tool"]: c["result"] for c in tool_calls(messages) if c["has_result"]}
        for condition in g.when if not unknown else []:
            try:
                if not holds(condition, args, facts):
                    return "allow"
            except (KeyError, TypeError):
                unknown = True
        return "hold" if unknown else g.action

    def _record(self, run_id, g, tool, args, status) -> str:
        hold_id = uuid.uuid4().hex[:12]
        self.store.write(hold.insert().values(
            hold_id=hold_id, run_id=run_id, guard=g.name, tool=tool, arguments=self.store.cipher.seal(args),
            fingerprint=self._print(run_id, g, tool, args), reason=g.reason, status=status, at=now()))  # fmt: skip
        return hold_id

    def _print(self, run_id, g, tool, args) -> str:
        from replay.sandbox import call_key

        return self.store.cipher.mac(f"hold:{run_id}:{g.name}:{call_key(tool, args, self.adapter.spec(tool))}")

    def _block(self, run_id, g: Guard, tool, args) -> str:
        self._record(run_id, g, tool, args, "blocked")
        return f"Blocked by policy: {g.reason} Do not try this again."

    def _hold(self, run_id, g: Guard, tool, args) -> str | None:
        q = sa.select(hold).where(hold.c.fingerprint == self._print(run_id, g, tool, args))
        # A refusal stands for the rest of the task. An approval is good for one use: the same refund twice
        # needs two approvals. A retry of a request that is still waiting joins the question already asked.
        known = q.where(hold.c.status.in_(("rejected", "pending"))).order_by(hold.c.at.desc())
        earlier = self.store.one(known) if run_id else None
        if earlier and earlier["status"] == "rejected":
            return _refused(g)
        hold_id = earlier["hold_id"] if earlier else self._record(run_id, g, tool, args, "pending")
        deadline = time.monotonic() + self.wait_s
        while time.monotonic() < deadline:
            row = self.store.one(sa.select(hold.c.status).where(hold.c.hold_id == hold_id))
            if row["status"] == "approved":
                return None
            if row["status"] == "rejected":
                return _refused(g)
            time.sleep(self.poll_s)
        with self.store.engine.begin() as c:
            late = c.execute(hold.update().where(hold.c.hold_id == hold_id, hold.c.status == "pending")
                             .values(status="expired"))  # fmt: skip
        if late.rowcount == 0:  # decided in the last instant
            row = self.store.one(sa.select(hold.c.status).where(hold.c.hold_id == hold_id))
            return None if row["status"] == "approved" else _refused(g)
        return f"Not carried out: {g.reason} A person must decide and has not yet done so. Say that it is under review."


def _refused(g: Guard) -> str:
    return f"A person reviewed this and refused it: {g.reason} Do not try this again."


def holds(c: Condition, args: dict[str, Any], facts: dict[str, Any]) -> bool:
    left = get_path(args, c.arg) if c.arg else _fact(c.fact, facts)
    right = _fact(c.than_fact, facts) if c.than_fact else c.value
    if left is None or right is None:
        raise KeyError("unknown")
    return OPS[c.op](left, right)


def _fact(path: str, facts: dict[str, Any]) -> Any:
    tool, _, rest = path.partition(".")
    return get_path(facts[tool], rest)


def decide_hold(store: Store, hold_id: str, approve: bool, by: str) -> None:
    with store.engine.begin() as c:
        done = c.execute(hold.update().where(hold.c.hold_id == hold_id, hold.c.status == "pending")
                         .values(status="approved" if approve else "rejected", decided_by=by, decided_at=now()))  # fmt: skip
    if done.rowcount == 0:
        raise Refused("this action is no longer waiting for a decision")

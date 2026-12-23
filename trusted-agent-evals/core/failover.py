"""Decide which model takes a live call, and when, so that trouble at a provider never turns into a stampede.

- A model that fails is skipped. One trial call at a time looks for its recovery, at growing intervals.
- Calls that move to a backup are let in at a low rate that doubles every few seconds, within the backup's limits.
- A recovered model gets its traffic back in steps, always the same tasks first, so that caches stay useful.
- Being throttled (429) is not an outage: the pace is cut, then creeps up again; what doesn't fit goes to a backup.
- What fits nowhere waits in line, urgent calls first, and is refused with a Retry-After when the wait is over.

State is kept per gateway process. With several processes, set GATEWAY_REPLICAS so that they share the limits.
"""

from __future__ import annotations

import bisect
import hashlib
import itertools
import logging
import math
import random
import threading
import time
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa

from core.config import Catalog, Limits
from core.store import Store, decision, incident, now

log = logging.getLogger("failover")
FAILURES_TO_OPEN, COOLDOWN_S, MAX_COOLDOWN_S, PROOF_TTL_S = 3, 30.0, 300.0, 30.0
RECENT, BAD_SHARE = 20, 0.5  # half of the last 20 calls failing is an outage too, even if not in a row
RETURN_STEPS, RETURN_STEP_S = (0.05, 0.25, 0.5), 30.0  # share of tasks given back to a recovered model
PRIORITIES = {"high": (0, 1.0), "normal": (1, 1.0), "low": (2, 0.25)}  # rank, share of the longest wait
RETRY_ROUNDS, RETRY_SHARE = 2, 0.1  # retries may add at most a tenth to the traffic


def is_outage(status: int) -> bool:
    return status == 408 or status >= 500


def should_move(status: int) -> bool:
    return status == 429 or is_outage(status)


class NoCapacity(Exception):
    def __init__(self, retry_after: int):
        super().__init__("no model has room for this call right now")
        self.retry_after = retry_after


@dataclass
class Breaker:
    failures: int = 0
    opened: float | None = None  # None means healthy
    cooldown: float = 0.0
    trial: float | None = None  # when the trial call left
    returning: float | None = None  # when it answered again
    recent: deque = field(default_factory=lambda: deque(maxlen=RECENT))
    last_error: str = ""


@dataclass
class Bucket:
    rate: float  # per second
    level: float
    at: float
    burst_s: float = 0.25  # how much may go out at once

    @property
    def size(self) -> float:
        return max(1.0, self.rate * self.burst_s)

    def refill(self, t: float, rate: float) -> None:
        self.rate = rate
        self.level = min(self.size, self.level + max(0.0, t - self.at) * rate)
        self.at = t


class Pace:
    """How fast one model may be called."""

    FLOOR, HOLD_S, GROWTH, FORGET_S = 0.2, 5.0, 1.03, 300.0
    RESERVE = 0.2  # of the room, kept for the model's own traffic when others move to it

    def __init__(self, limits: Limits, replicas: int, start_rps: float, double_s: float, t: float):
        self.ceiling = (limits.requests_per_minute or math.inf) / 60 / replicas
        self.token_rate = (limits.tokens_per_minute or math.inf) / 60 / replicas
        self.rate, self.start, self.double = self.ceiling, start_rps, double_s
        self.calls = Bucket(self.rate, max(1.0, self.rate), t)
        self.tokens = Bucket(self.token_rate, max(1.0, self.token_rate), t, 10.0)
        self.ramp = Bucket(start_rps, max(1.0, start_rps), t)
        self.ramp_from = self.last_moved = self.cut_at = -math.inf
        self.closed_until, self.grown_at = -math.inf, t
        self.sent: deque = deque(maxlen=2000)

    def take(self, tokens: int, moved: bool, t: float) -> float:
        """0 if the call may go now, else the seconds after which it is worth asking again."""
        self._grow(t)
        self.calls.refill(t, self.rate)
        self.tokens.refill(t, self.token_rate)
        if t < self.closed_until:
            return self.closed_until - t
        need = 1.0 + (self.RESERVE * self.calls.size if moved and 2 <= self.calls.size < math.inf else 0)
        waits = [_wait(self.calls, need), _wait(self.tokens, min(tokens, self.tokens.size))]
        if moved:
            if t - self.last_moved > 6 * self.double:
                self.ramp_from, self.ramp.level = t, max(1.0, self.start)
            doublings = min(40.0, (t - self.ramp_from) / self.double)
            self.ramp.refill(t, min(self.rate, self.start * 2**doublings))
            waits.append(_wait(self.ramp, 1.0))
        if max(waits) > 0:
            return max(waits)
        self.calls.level -= 1
        self.tokens.level -= tokens
        if moved:
            self.ramp.level -= 1
            self.last_moved = t
        self.sent.append(t)
        return 0.0

    def throttled(self, t: float, retry_after: float | None) -> None:
        if retry_after:
            self.closed_until = max(self.closed_until, t + min(retry_after, 60.0))
        if t - self.cut_at < 1.0:
            return  # answers to one burst arrive together; they count once
        seen = sum(t - s <= 5 for s in self.sent) / 5
        self.rate = max(self.FLOOR, min(self.rate, seen or self.rate) * 0.7)
        if self.rate == math.inf:
            self.rate = 1.0
        self.cut_at = self.grown_at = t
        self.calls.level = min(self.calls.level, 1.0)

    def _grow(self, t: float) -> None:
        if self.rate < self.ceiling and t - self.cut_at > self.HOLD_S:
            grown = self.rate * self.GROWTH ** max(0.0, t - max(self.grown_at, self.cut_at + self.HOLD_S))
            self.rate = self.ceiling if t - self.cut_at > self.FORGET_S else min(self.ceiling, grown)
        self.grown_at = t


def _wait(b: Bucket, need: float) -> float:
    return 0.0 if b.level >= need - 1e-9 else (need - b.level) / b.rate


class Failover:
    def __init__(self, store: Store, catalog: Catalog, cooldown_s: float = COOLDOWN_S, replicas: int = 1,
                 max_wait_s: float = 15.0, start_rps: float = 5.0, double_s: float = 10.0, max_waiting: int = 100,
                 clock: Callable[[], float] = time.monotonic, rng: random.Random | None = None):  # fmt: skip
        self.store, self.catalog, self.cooldown = store, catalog, cooldown_s
        self.replicas, self.max_wait, self.start_rps, self.double_s = replicas, max_wait_s, start_rps, double_s
        self.max_waiting, self.clock, self.rng = max_waiting, clock, rng or random.Random()
        self.return_step_s, self.backoff_s = RETURN_STEP_S, 0.5
        self.counters: Counter[str] = Counter()
        self._state: dict[str, Breaker] = defaultdict(Breaker)
        self._paces: dict[str, tuple[Limits, Pace]] = {}
        self._lines: dict[str, list[tuple[int, int]]] = defaultdict(list)  # who waits, by first choice
        self._number = itertools.count()
        self._spare_retries = 5.0
        self._lock = threading.RLock()
        self._proven: tuple[float, set[str]] = (-1e9, set())

    # -- which models may be used ----------------------------------------------------------

    def proven(self) -> set[str]:
        """Models that passed the release gate on this customer's own test set."""
        at, found = self._proven
        if time.monotonic() - at > PROOF_TTL_S:
            try:
                found = proven_models(self.store)
                self._proven = (time.monotonic(), found)
            except Exception:  # the database being down must not stop failover: use what we last knew
                log.exception("could not refresh the list of proven backups")
        return found

    def path(self, model: str) -> list[dict[str, Any]]:
        """The model and its backups, and why any of them would be skipped."""
        m = self.catalog.models[model]
        out = [{"model": model, "provider": m.provider, "usable": True, "why_not": None}]
        for name in m.backups:
            b = self.catalog.models[name]
            why = None
            if not b.approved_for_customer_data:
                why = "not approved for customer data"
            elif not m.allow_unproven_backups and name not in self.proven():
                why = "has not passed the release gate on your tasks"
            out.append({"model": name, "provider": b.provider, "usable": why is None, "why_not": why})
        return out

    def order(self, model: str, key: str = "") -> list[str]:
        """Models that may take a call of this task now, best first. Several backups share the tasks between them."""
        usable = [p["model"] for p in self.path(model) if p["usable"]]
        with self._lock:
            t = self.clock()
            backups = [m for m in usable[1:] if self._takes(m, key, t)]
            backups.sort(key=lambda m: _place(key, m, self.catalog.models[m].limits))
            first = [model] if self._takes(model, key, t) else []
            if not first and self._state[model].returning is not None:
                return [*backups, model]  # healthy enough to be the last resort
            return [*first, *backups]

    def _takes(self, model: str, key: str, t: float) -> bool:
        b = self._state[model]
        if b.returning is not None:
            return _hash("return:" + key) < self._share(b, t)
        if b.opened is None:
            return True
        busy = b.trial is not None and t - b.trial < 120
        return t - b.opened >= b.cooldown and not busy  # exactly one call finds out whether it is back

    def _share(self, b: Breaker, t: float) -> float:
        step = int((t - b.returning) / self.return_step_s) if self.return_step_s > 0 else len(RETURN_STEPS)
        return RETURN_STEPS[step] if step < len(RETURN_STEPS) else 1.0

    # -- letting calls through -------------------------------------------------------------

    def calls(self, wanted: str, key: str = "", tokens: int = 0, priority: str = "normal") -> Iterator[str]:
        """Models to try, one after another; report each result. Blocks while the call has to wait its turn."""
        for what in self.plan(wanted, key, tokens, priority):
            if isinstance(what, float):
                time.sleep(what)
            else:
                yield what

    def plan(self, wanted: str, key: str, tokens: int, priority: str) -> Iterator[str | float]:
        """The same as steps: a model to call now, or seconds to wait. Raises NoCapacity."""
        rank, patience = PRIORITIES.get(priority, PRIORITIES["normal"])
        me = (rank, next(self._number))
        started = self.clock()
        deadline = started + self.max_wait * patience
        tried: set[str] = set()
        rounds, line = 0, None
        with self._lock:
            self._spare_retries = min(20.0, self._spare_retries + RETRY_SHARE)
        try:
            while True:
                names = [m for m in self.order(wanted, key) if m not in tried]
                if not names and tried:
                    delay = self._retry_delay(rounds)
                    if delay is None or self.clock() + delay > deadline:
                        return
                    rounds += 1
                    tried.clear()
                    yield delay
                    continue
                with self._lock:
                    first = names[0] if names else wanted
                    if line != first:
                        self._leave(line, me)
                        line = first
                        bisect.insort(self._lines[line], me)
                    name, wait = self._admit(names, wanted, tokens, me, line)
                if name:
                    waited = self.clock() - started
                    self.counters["waited"] += waited > 0.05 and rounds == 0 and not tried
                    line = None
                    yield name
                    tried.add(name)
                elif self.clock() >= deadline or wait is None:
                    self.counters["refused"] += 1
                    raise NoCapacity(self._retry_after(first))
                else:
                    yield float(min(max(wait, 0.02), 0.5, max(0.02, deadline - self.clock())))
        finally:
            with self._lock:
                self._leave(line, me)

    def _admit(self, names, wanted, tokens, me, line) -> tuple[str | None, float | None]:
        waiting, t = self._lines[line], self.clock()
        if len(waiting) > self.max_waiting and waiting[-1] == me:
            return None, None  # the line is full, and everyone in it is at least as urgent
        if waiting[0] != me:
            return None, 0.05
        waits = [1.0]
        for name in names:
            wait = self._pace(name, t).take(tokens, name != wanted, t)
            if not wait:
                waiting.pop(0)
                b = self._state[name]
                if b.opened is not None:
                    b.trial = t
                self.counters["moved"] += name != wanted
                return name, 0.0
            waits.append(wait)
        return None, min(waits)

    def _leave(self, line: str | None, me: tuple[int, int]) -> None:
        if line is not None and me in self._lines[line]:
            self._lines[line].remove(me)

    def _pace(self, name: str, t: float) -> Pace:
        limits = self.catalog.models[name].limits
        known = self._paces.get(name)
        if known is None or known[0] != limits:
            known = self._paces[name] = (limits, Pace(limits, self.replicas, self.start_rps, self.double_s, t))
        return known[1]

    def _retry_delay(self, rounds: int) -> float | None:
        with self._lock:
            if rounds >= RETRY_ROUNDS or self._spare_retries < 1:
                return None
            self._spare_retries -= 1
            self.counters["retried"] += 1
        return self.backoff_s * 2**rounds * self.rng.uniform(0.5, 1.5)  # spread out, so that retries don't align

    def _retry_after(self, name: str) -> int:
        with self._lock:
            pace = self._pace(name, self.clock())
            seconds = 1 + len(self._lines[name]) / max(pace.rate, 0.1)
        return round(min(60.0, seconds) * self.rng.uniform(1.0, 1.5)) + 1

    # -- what happened ---------------------------------------------------------------------

    def report(self, model: str, status: int, retry_after: float | None = None) -> None:
        with self._lock:
            b, t = self._state[model], self.clock()
            opened = closed = False
            if status == 429:
                self.counters["throttled"] += 1
                self._pace(model, t).throttled(t, retry_after)
                b.trial = None
            elif is_outage(status):
                b.failures += 1
                b.recent.append(False)
                b.last_error = f"status {status}"
                bad = len(b.recent) >= RECENT // 2 and b.recent.count(False) / len(b.recent) >= BAD_SHARE
                relapsed = b.returning is not None and (b.failures >= 2 or bad)
                if b.opened is not None or relapsed or b.failures >= FAILURES_TO_OPEN or bad:
                    opened = b.opened is None and b.returning is None
                    again = b.opened is None or b.trial is not None  # late answers to old calls don't count
                    if again:
                        grown = b.cooldown * 2 if not opened else self.cooldown
                        b.cooldown = min(MAX_COOLDOWN_S, grown) * self.rng.uniform(1.0, 1.2)
                        b.opened, b.trial, b.returning = t, None, None
                        b.recent.clear()
            else:
                b.failures = 0
                b.recent.append(True)
                if b.opened is not None and b.trial is not None:
                    b.opened, b.trial, b.returning = None, None, t
                    b.recent.clear()
                    log.warning("%s answers again; its tasks return in steps", model)
                if b.returning is not None and self._share(b, t) >= 1:
                    b.returning, b.cooldown, closed = None, 0.0, True
        try:
            if opened:
                log.warning("%s is down; calls move to its backup", model)
                self._open_incident(model, f"status {status}")
            elif closed:
                log.warning("%s has recovered", model)
                self.store.write(incident.update().where(incident.c.model == model, incident.c.closed_at.is_(None))
                                 .values(closed_at=now()))  # fmt: skip
        except Exception:
            log.exception("could not record the incident")

    def _open_incident(self, model: str, reason: str) -> None:
        with self.store.engine.begin() as c:
            q = sa.select(incident.c.id).where(incident.c.model == model, incident.c.closed_at.is_(None))
            if not c.execute(q).first():  # another gateway process may have seen it first
                backup = ", ".join(p["model"] for p in self.path(model)[1:] if p["usable"]) or None
                c.execute(incident.insert().values(model=model, backup=backup, reason=reason, opened_at=now()))

    def health(self) -> dict[str, dict[str, Any]]:
        """What each model is doing, for the console."""
        with self._lock:
            t, out = self.clock(), {}
            for m in self.catalog.models:
                b, pace = self._state[m], self._pace(m, t)
                state = "down" if b.opened is not None else "returning" if b.returning is not None else "up"
                slowed = pace.rate < pace.ceiling
                out[m] = {
                    "state": "slowed" if state == "up" and slowed else state,
                    "share": self._share(b, t) if b.returning is not None else 0.0 if b.opened is not None else 1.0,
                    "per_second": sum(t - s <= 10 for s in pace.sent) / 10,
                    "allowed_per_second": None if pace.rate == math.inf else pace.rate,
                    "waiting": len(self._lines[m]),
                    "last_error": b.last_error if state != "up" else None,
                }  # fmt: skip
            return out


def _hash(text: str) -> float:
    return int(hashlib.sha256(text.encode()).hexdigest()[:13], 16) / 16**13


def _place(key: str, model: str, limits: Limits) -> float:
    """Each task keeps to one backup, and a backup with twice the room gets twice the tasks."""
    return -math.log(max(_hash(f"{model}:{key}"), 1e-12)) / (limits.requests_per_minute or 1000)


def proven_models(store: Store) -> set[str]:
    out = set()
    for d in store.rows(sa.select(decision.c.record).where(decision.c.result == "ship")):
        if d["record"]["policy"]["needs_test_set"]:
            cfg = store.get_config(d["record"]["versions"]["configs"]["candidate"]["id"])
            if cfg.model:
                out.add(cfg.model)
    return out

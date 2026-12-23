"""Keep agents answering when a model provider goes down.

Each model lists backups on other providers. A failed call is retried on the first usable backup at once.
After repeated failures the model is skipped entirely, and one trial call at a time checks for recovery.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa

from core.config import Catalog
from core.store import Store, decision, incident, now

log = logging.getLogger("failover")
FAILURES_TO_OPEN, COOLDOWN_S, PROOF_TTL_S = 3, 30.0, 30.0


def is_outage(status: int) -> bool:
    return status in (408, 429) or status >= 500


@dataclass
class Breaker:
    failures: int = 0
    opened: float | None = None  # monotonic time; None means healthy
    trial: bool = False
    last_error: str = ""


class Failover:
    def __init__(self, store: Store, catalog: Catalog, cooldown_s: float = COOLDOWN_S):
        self.store, self.catalog, self.cooldown = store, catalog, cooldown_s
        self._state = {m: Breaker() for m in catalog.models}
        self._lock = threading.Lock()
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
        """The model and its backups in order, and why any of them would be skipped."""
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

    def order(self, model: str) -> Iterator[str]:
        """Models to try for one call. Those known to be down are skipped unless nothing else is left."""
        usable = [p["model"] for p in self.path(model) if p["usable"]]
        up = [m for m in usable if self._may_try(m)]
        yield from up or usable[:1]

    def _may_try(self, model: str) -> bool:
        with self._lock:
            b = self._state[model]
            if b.opened is None:
                return True
            if time.monotonic() - b.opened >= self.cooldown and not b.trial:
                b.trial = True  # exactly one call finds out whether it is back
                return True
            return False

    # -- what happened ---------------------------------------------------------------------

    def report(self, model: str, status: int) -> None:
        with self._lock:
            b = self._state[model]
            opened = closed = False
            if is_outage(status):
                b.failures += 1
                b.last_error = f"status {status}"
                if b.opened is not None or b.failures >= FAILURES_TO_OPEN:
                    opened = b.opened is None
                    b.opened, b.trial = time.monotonic(), False
            else:
                closed = b.opened is not None
                b.failures, b.opened, b.trial = 0, None, False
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
                backup = next((p["model"] for p in self.path(model)[1:] if p["usable"]), None)
                c.execute(incident.insert().values(model=model, backup=backup, reason=reason, opened_at=now()))

    def health(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {
                m: {"state": "down" if b.opened is not None else "failing" if b.failures else "up",
                    "last_error": b.last_error if b.failures else None}
                for m, b in self._state.items()
            }  # fmt: skip


def proven_models(store: Store) -> set[str]:
    out = set()
    for d in store.rows(sa.select(decision.c.record).where(decision.c.result == "ship")):
        if d["record"]["policy"]["needs_test_set"]:
            cfg = store.get_config(d["record"]["versions"]["configs"]["candidate"]["id"])
            if cfg.model:
                out.add(cfg.model)
    return out

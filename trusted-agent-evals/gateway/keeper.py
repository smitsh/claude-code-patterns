"""What a running gateway does between calls: follow the catalog, move a rollout along, and say how it is doing."""

from __future__ import annotations

import logging
import os
import socket
import threading
import time

from core.platform import Platform
from core.store import gateway_state, now
from gate import rollout

log = logging.getLogger("keeper")
EVERY_S = 5.0


def start(p: Platform, engine) -> threading.Thread:
    me = f"{socket.gethostname()}:{os.getpid()}"

    def loop() -> None:
        while True:
            try:
                look(p, engine, me)
            except Exception:
                log.exception("housekeeping failed; trying again")
            time.sleep(EVERY_S)

    t = threading.Thread(target=loop, daemon=True, name="keeper")
    t.start()
    return t


def look(p: Platform, engine, me: str) -> None:
    p.reload_catalog()
    p.refresh_judge()
    record = {"models": engine.failover.health(), "counters": dict(engine.failover.counters)}
    p.store.write(gateway_state.delete().where(gateway_state.c.process == me),
                  gateway_state.insert().values(process=me, at=now(), record=record))  # fmt: skip
    rollout.tick(p.store, rollout.load(p.settings.rollout_policy))

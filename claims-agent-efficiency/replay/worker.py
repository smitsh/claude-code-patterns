"""Replay worker: python -m replay.worker

AGENT names the agent to drive, as module:function (see replay.runner.Agent).
"""

from __future__ import annotations

import importlib
import logging
import os
import threading
import time

from gateway.app import build_store
from gateway.config import load_catalog
from gateway.settings import Settings
from replay.runner import Agent, Runner, http_send


def load_agent(spec: str) -> Agent:
    module, _, name = spec.partition(":")
    return getattr(importlib.import_module(module), name)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings.from_env()
    runner = Runner(
        build_store(settings),
        load_catalog(settings.config_dir),
        load_agent(os.environ.get("AGENT", "sim.agent:run_claim")),
        http_send(os.environ.get("GATEWAY_URL", "http://localhost:8000"), settings.admin_token),
    )

    def loop() -> None:
        while True:
            try:
                if runner.run_next():
                    continue
            except Exception:
                logging.exception("worker loop error")
            time.sleep(2)

    threads = [threading.Thread(target=loop) for _ in range(int(os.environ.get("CONCURRENCY", "8")))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


if __name__ == "__main__":
    main()

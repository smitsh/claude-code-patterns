"""The whole system in one process, for tests and the demo. Same code paths, no sockets."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from gateway.blobs import Cipher, FileBlobStore, MemoryBlobStore
from gateway.config import load_catalog, load_configs
from gateway.service import Gateway
from gateway.settings import ROOT
from gateway.store import Store
from replay.runner import Agent, Runner
from sim.agent import run_claim
from sim.provider import Provider

# Fixed so that demo answers repeat. It protects nothing: everything here is synthetic.
DEMO_KEY = "c3ludGhldGljLWRlbW8ta2V5LW5vdC1hLXNlY3JldCE="


class Local:
    def __init__(
        self,
        db_url: str,
        provider: Provider | None = None,
        key: str = DEMO_KEY,
        blob_dir: Path | None = None,
        config_dir: Path = ROOT / "configs",
        extra_configs: dict | None = None,
    ):
        os.environ.setdefault("FRONTIER_BASE_URL", "http://sim")
        os.environ.setdefault("SMALL_BASE_URL", "http://sim")
        self.provider = provider or Provider()
        self.requests: list[httpx.Request] | None = None  # set to [] to capture upstream traffic
        self.catalog = load_catalog(config_dir)
        self.configs = {**load_configs(config_dir, self.catalog), **(extra_configs or {})}
        cipher = Cipher(key)
        self.store = Store(db_url, FileBlobStore(cipher, blob_dir) if blob_dir else MemoryBlobStore(cipher))
        self.store.create_schema()
        self.store.sync_configs(self.configs, "baseline")
        self.gateway = Gateway(
            self.store,
            self.catalog,
            self.configs,
            httpx.Client(transport=httpx.MockTransport(self._upstream)),
        )

    def _upstream(self, request: httpx.Request) -> httpx.Response:
        if self.requests is not None:
            self.requests.append(request)
        return httpx.Response(200, json=self.provider.complete(json.loads(request.content)))

    def send(self, body, headers):
        r = self.gateway.complete(body, headers["x-task-id"], headers["x-step-type"], internal=True)
        return r.status, r.body

    def drain(self, workers: int = 1, agent: Agent = run_claim) -> None:
        runner = Runner(self.store, self.catalog, agent, self.send)

        def loop():
            while runner.run_next():
                pass

        with ThreadPoolExecutor(workers) as pool:
            for f in [pool.submit(loop) for _ in range(workers)]:
                f.result()

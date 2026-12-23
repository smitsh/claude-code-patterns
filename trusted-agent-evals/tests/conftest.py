import json
import os
import threading
import time
from pathlib import Path

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from adapters.demo.agent import run_agent
from adapters.demo.data import make_ticket
from adapters.demo.model import ERRORS
from adapters.demo.scenario import ticket_tools
from core.config import Config
from core.platform import Platform, Settings
from core.store import md
from gate.gate import Policy
from gateway.tracker import PLAIN
from replay.capture import import_tasks
from replay.evaluate import evaluate

ROOT = Path(__file__).parent.parent
TOKEN = "test-gateway-token-123"
LOOSE = Policy(min_paired_tasks=1, non_inferiority_margin=0.3, max_new_severe_errors=0)


class World:
    """One deployment with the simulated demo agent."""

    def __init__(self, url: str, domain: str = "demo"):
        self.settings = Settings(url, "memory:", Fernet.generate_key().decode(), domain,
                                 str(ROOT / "configs" / domain / "catalog.yaml"), TOKEN, hold_wait_s=0.0)  # fmt: skip
        self.p = Platform(self.settings)
        self.store, self.adapter = self.p.store, self.p.adapter
        self.app, self.engine, self.tracker, self.guards = self.p.gateway()
        self.guards.poll_s = 0.01
        self.engine.failover.start_rps, self.engine.failover.backoff_s = 1000.0, 0.01
        self.http = TestClient(self.app, headers={"authorization": f"Bearer {TOKEN}"})

    def ask(self, body, **headers):
        return self.http.post("/v1/chat/completions", json=body, headers=headers)

    def live(self, ticket, quirks=frozenset(), headers=None, clock=None):
        def complete(body):
            r = self.ask(body, **(headers or {}))
            assert r.status_code == 200, r.text
            return r.json()

        history = run_agent(ticket, complete, ticket_tools(ticket), clock or (lambda: str(time.time())), quirks)
        self.tracker.flush()
        return json.loads(history[-1]["content"])["decision"] if history[-1]["content"][:1] == "{" else None

    def tasks(self, n, quirks=frozenset({"volatile"}), start=0):
        """Replayable tasks with verified outcomes, without going through the gateway."""
        rows = []
        for i in range(start, start + n):
            t = make_ticket(i)
            rows.append({"calls": self.record(t, quirks), "outcome": t["outcome"], "verified_by": "test",
                         "captured_at": "2026-11-01T09:00:00+00:00"})  # fmt: skip
        import_tasks(self.store, self.adapter, rows, "test")
        self.store.add_config(PLAIN)

    def record(self, ticket, quirks):
        """An agent's own log of its calls, as a company might export it."""
        calls = []

        def complete(body):
            answer = self.p.transport.sim("sim:demo").complete({**body, "model": "large-model-b"}, 0)
            calls.append({"request": json.loads(json.dumps(body)), "response": answer})
            return answer

        run_agent(ticket, complete, ticket_tools(ticket), lambda: "09:00", quirks)
        return calls

    def run(self, dataset, cfg=PLAIN, repeats=1, **kw):
        return evaluate(self.p, dataset, cfg if isinstance(cfg, Config) else Config(**cfg), repeats, **kw)

    def rows(self, table, *where):
        return self.store.rows(sa.select(table).where(*where))


@pytest.fixture(autouse=True)
def no_random_slips(monkeypatch):
    """The simulated large models misjudge about 1 task in 250. A test that wants mistakes plants its own."""
    for name in ("large-model", "large-model-b"):
        monkeypatch.setitem(ERRORS, name, (0.0, 0.0))


@pytest.fixture
def db_url(tmp_path):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        yield f"sqlite:///{tmp_path}/test.db"
        return
    engine = sa.create_engine(url)
    md.drop_all(engine)
    yield url
    engine.dispose()


@pytest.fixture
def world(db_url):
    w = World(db_url)
    yield w
    w.tracker.flush()
    w.store.engine.dispose()


@pytest.fixture
def serve():
    """Run an app on a real port."""
    import uvicorn

    servers = []

    def start(app) -> str:
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        while not server.started:
            time.sleep(0.01)
        servers.append(server)
        return f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"

    yield start
    for s in servers:
        s.should_exit = True

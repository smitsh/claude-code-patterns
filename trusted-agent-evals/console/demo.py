"""A deployment filled with simulated history, plus live simulated traffic. Nothing here calls a real model."""

from __future__ import annotations

import json
import os
import random
import secrets
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import timedelta
from multiprocessing import get_context
from pathlib import Path

import httpx
import sqlalchemy as sa
from cryptography.fernet import Fernet

from adapters.demo.agent import run_agent
from adapters.demo.data import make_ticket
from core.config import Config
from core.platform import Platform, Settings
from core.store import hold, incident, now, run, task

ROOT = Path(__file__).parent.parent
QUIRKS = frozenset({"volatile"})  # the demo agent puts the time and a request id at the top of its prompt
AGENT = "refund-agent-v3"


def ticket_tools(ticket):
    known = {json.dumps([c["tool"], c["args"]], sort_keys=True): c["result"] for c in ticket["calls"]}

    def call(tool, args):
        return known.get(json.dumps([tool, args], sort_keys=True), {"status": "refunded"})

    return call


def run_ticket(http, token: str, n: int, seed: int = 0) -> dict:
    """One ticket through the gateway, exactly as an outside agent would send it."""
    ticket = make_ticket(n, seed)

    def complete(body):
        headers = {"authorization": f"Bearer {token}", "x-agent-id": AGENT}
        r = http.post("/v1/chat/completions", json=body, headers=headers)
        r.raise_for_status()
        return r.json()

    run_agent(ticket, complete, ticket_tools(ticket), lambda: time.strftime("%H:%M:%S"), QUIRKS)
    return ticket


def outcome_row(ticket) -> dict:
    return {"external_id": ticket["ticket_id"], "label": ticket["outcome"], "verified_by": "synthetic ground truth"}


# -- history -------------------------------------------------------------------------------


def _live_batch(settings: Settings, numbers: list[int], outage: bool = False) -> None:
    from fastapi.testclient import TestClient

    from gateway.app import create_app
    from gateway.guard import Guards, decide_hold
    from gateway.tracker import Tracker

    class Reviewer(Guards):
        """A stand-in for the person who answers held actions."""

        def _hold(self, run_id, g, tool, args):
            decide_hold(self.store, self._record(run_id, g, tool, args, "pending"), True, "simulated reviewer")

    p = Platform(settings)
    engine = p.live_engine()
    engine.failover.cooldown = 0.0
    if outage:
        p.transport.outages.add("provider-a")
    tracker = Tracker(p.store, p.adapter, engine.counters)
    app = create_app(engine, tracker, Reviewer(p.store, p.adapter), settings.gateway_token)
    http = TestClient(app)
    for n in numbers:
        run_ticket(http, settings.gateway_token, n)
    if outage:  # one more ticket finds the provider back
        p.transport.outages.clear()
        run_ticket(http, settings.gateway_token, max(numbers) + 1)
    tracker.flush()
    lost = {k: v for k, v in engine.counters.items() if k in ("untracked", "unlinked", "trace_lost", "fail_open")}
    if lost:
        raise RuntimeError(f"seeding went wrong: {lost}")


def _live(settings: Settings, first: int, count: int, processes: int) -> None:
    numbers = list(range(first, first + count))
    with ProcessPoolExecutor(processes, mp_context=get_context("spawn")) as pool:
        for job in [pool.submit(_live_batch, settings, numbers[i::processes]) for i in range(processes)]:
            job.result()


def _spread(p: Platform, first: int, count: int, days_ago: float, until: float) -> None:
    """Give a batch of tickets start times across a period, busier by day than by night."""
    rng = random.Random(first)
    ids = {make_ticket(n)["ticket_id"] for n in range(first, first + count)}
    rows = p.store.rows(sa.select(run.c.run_id, run.c.task_id, task.c.external_id)
                        .join(task, task.c.task_id == run.c.task_id).where(run.c.kind == "live"))  # fmt: skip
    with p.store.engine.begin() as c:
        for r in rows:
            if r["external_id"] in ids:
                at = now() - timedelta(days=rng.uniform(until, days_ago), seconds=rng.uniform(0, 60))
                c.execute(run.update().where(run.c.run_id == r["run_id"]).values(started_at=at, updated_at=at))
                c.execute(task.update().where(task.c.task_id == r["task_id"]).values(captured_at=at))
                c.execute(hold.update().where(hold.c.run_id == r["run_id"]).values(at=at, decided_at=at))


def seed(settings: Settings, processes: int = 4, scale: float = 1.0, say=print) -> None:
    from gate.cli import save_report
    from gate.gate import approve, decide, freeze, load_policy
    from gateway.tracker import PLAIN
    from optimize.suggest import suggest, try_out
    from optimize.waste import analyse, traces_for
    from replay.capture import add_outcomes, promote
    from replay.evaluate import evaluate

    p = Platform(settings)
    dev, test = int(200 * scale), int(1000 * scale)
    first_batch = dev + test + int(40 * scale)
    say(f"1/6  {first_batch} tickets go through the gateway, with the agent as it is")
    _live(settings, 0, first_batch, processes)
    _spread(p, 0, first_batch, 30, 8)
    add_outcomes(p.store, p.adapter, (outcome_row(make_ticket(n)) for n in range(first_batch)), "demo")
    promote(p.store, p.adapter, idle_s=0)
    freeze(p.store, "demo-test", "demo", "test", test)
    freeze(p.store, "demo-dev", "demo", "dev", dev)

    say("2/6  finding waste, and trying each fix on the development set")
    found = analyse(traces_for(p.store, "demo-dev"), p.catalog, p.adapter)
    save_report(p, found)
    configs, _ = suggest(found, p.catalog, p.adapter, "fix")

    def on_dev(cfg):
        return evaluate(p, "demo-dev", cfg, 3, processes)

    policy = load_policy(ROOT / "policies" / "dev.yaml")
    if scale < 1:
        policy = policy.model_copy(update={"min_paired_tasks": 1, "non_inferiority_margin": 0.2, "severe_margin": 0.2})
    best = try_out(p.store, configs, on_dev(PLAIN), policy, "fix", on_dev)["best"]
    if best is None:
        raise RuntimeError("no fix passed on the development set")

    say(f"3/6  the best combination ({best.config_id}) on the frozen test set, once")
    policy = load_policy(ROOT / "policies" / "noisy-agent.yaml")
    if scale < 1:
        policy = policy.model_copy(update={"min_paired_tasks": 1, "non_inferiority_margin": 0.2, "severe_margin": 0.2})
    base = evaluate(p, "demo-test", PLAIN, 3, processes)
    release = decide(p.store, base, evaluate(p, "demo-test", best, 3, processes), policy)

    say("4/6  a backup model on another provider, and a harmful prompt change, on the same tasks")
    backup = Config(config_id="backup-large-model-b", model="large-model-b",
                    description="Use large-model-b, from another provider, for every step.")  # fmt: skip
    decide(p.store, base, evaluate(p, "demo-test", backup, 3, processes), policy)
    harmful = best.model_copy(update={
        "config_id": "shorter-prompt", "prompts": {"Decline if the item is a final sale.\n": ""},
        "description": "Shorten the prompt by removing a rule that looked redundant."})  # fmt: skip
    decide(p.store, base, evaluate(p, "demo-test", harmful, 3, processes), policy)
    if release["result"] != "ship":
        say("     the gate blocked it, so the agent stays as it is")
    else:
        approve(p.store, release["decision_id"], "simulated approver")

    later = int(300 * scale)
    say(f"5/6  {later} more tickets, now with whatever is live")
    _live(settings, first_batch, later, processes)
    _spread(p, first_batch, later, 7.5, 0.1)
    down = first_batch + later
    say("6/6  an outage at provider-a")
    _live_batch(settings, list(range(down, down + 24)), outage=True)
    _spread(p, down, 25, 3.02, 3.0)
    begin = now() - timedelta(days=3.02)
    p.store.write(incident.update().values(opened_at=begin, closed_at=begin + timedelta(minutes=29)))
    known = (n for n in range(first_batch, down + 25) if n % 5)  # some outcomes are always still to come
    add_outcomes(p.store, p.adapter, (outcome_row(make_ticket(n)) for n in known), "demo")


# -- while it runs -------------------------------------------------------------------------


class Traffic:
    """New tickets keep arriving over real HTTP, so there is something to watch and to decide."""

    def __init__(self, url: str, token: str, outages: set[str], every_s: float = 5):
        self.outages, self.every = outages, every_s
        self.http = httpx.Client(base_url=url, timeout=900)
        self.token, self.seed = token, int(time.time()) % 10**6 + 100
        self.pool = ThreadPoolExecutor(12)

    def replay(self, settings: Settings) -> None:
        """What `agenteval worker` does in a real deployment."""
        from replay.evaluate import work

        threading.Thread(target=lambda: work(Platform(settings), None, 3), daemon=True, name="demo-replay").start()

    def set_outage(self, provider: str, down: bool) -> None:
        (self.outages.add if down else self.outages.discard)(provider)

    def one(self, n: int) -> None:
        try:
            ticket = run_ticket(self.http, self.token, n, self.seed)
            time.sleep(20)  # the verified outcome comes later than the answer
            self.http.post(
                "/v1/outcomes", json=[outcome_row(ticket)], headers={"authorization": f"Bearer {self.token}"}
            )
        except httpx.HTTPError as e:
            print(f"ticket {n}: {e}")

    def start(self) -> None:
        def loop():
            for n in range(10**6):
                self.pool.submit(self.one, n)
                time.sleep(self.every)

        threading.Thread(target=loop, daemon=True, name="demo-traffic").start()


def make_settings(folder: Path) -> tuple[Settings, dict[str, str]]:
    """Keys are made once and kept in the folder, readable by its owner only."""
    folder.mkdir(parents=True, exist_ok=True)
    kept = folder / "secrets.json"
    if not kept.exists():
        roles = ("executive", "reviewer", "approver", "admin")
        made = {"data_key": Fernet.generate_key().decode(), "gateway_token": secrets.token_urlsafe(24),
                "users": {r: secrets.token_urlsafe(24) for r in roles}}  # fmt: skip
        with os.fdopen(os.open(kept, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            json.dump(made, f)
    s = json.loads(kept.read_text())
    return Settings(
        database_url=f"sqlite:///{(folder / 'demo.db').resolve()}", blobs=str((folder / "blobs").resolve()),
        data_key=s["data_key"], domain="demo", catalog=str(ROOT / "configs" / "demo" / "catalog.yaml"),
        gateway_token=s["gateway_token"], hold_wait_s=600,
    ), s["users"]  # fmt: skip


def build(settings: Settings, tokens: dict[str, str], url: str):
    from console.app import _digest, create_console

    p = Platform(settings)
    gateway, *_ = p.gateway()
    traffic = Traffic(url, settings.gateway_token, p.transport.outages)
    users = [{"name": f"Demo {r}", "role": r, "token_sha256": _digest(t)} for r, t in tokens.items()]
    app = create_console(p, users, secure=False, demo=traffic)
    app.mount("/", gateway)
    # Actions left waiting by an earlier session have nobody waiting for the answer any more.
    p.store.write(hold.update().where(hold.c.status == "pending").values(status="expired"))
    p.store.write(incident.update().where(incident.c.closed_at.is_(None)).values(closed_at=now()))
    return app, traffic


def main(folder: Path, port: int, processes: int, quick: bool) -> None:
    import uvicorn

    settings, tokens = make_settings(folder)
    done = folder / "seeded"
    if not done.exists():
        if (folder / "demo.db").exists():
            raise SystemExit(f"{folder} holds a half-finished demo; delete it and start again")
        started = time.time()
        seed(settings, processes, 0.1 if quick else 1.0)
        done.touch()
        print(f"ready after {time.time() - started:.0f} seconds")
    url = f"http://127.0.0.1:{port}"
    app, traffic = build(settings, tokens, url)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=lambda: (_wait(url), traffic.start()), daemon=True).start()
    print(f"\nOpen {url} and sign in with one of these tokens. Each role sees something different.")
    for role, token in tokens.items():
        print(f"  {role:10} {token}")
    print("\nEverything in it is simulated. Ctrl-C stops it.")
    server.run()


def _wait(url: str) -> None:
    while True:
        try:
            httpx.get(url + "/healthz", timeout=2).raise_for_status()
            return
        except httpx.HTTPError:
            time.sleep(0.2)

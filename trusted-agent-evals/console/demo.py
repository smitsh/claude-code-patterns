"""A deployment filled with simulated history, plus live simulated traffic. Nothing here calls a real model."""

from __future__ import annotations

import json
import os
import random
import secrets
import shutil
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import timedelta
from importlib import import_module
from multiprocessing import get_context
from pathlib import Path

import httpx
import sqlalchemy as sa
import yaml
from cryptography.fernet import Fernet

from core.config import Config
from core.platform import Platform, Settings
from core.store import Refused, hold, incident, now, run, task

ROOT = Path(__file__).parent.parent
QUIRKS = frozenset({"volatile"})  # the demo agent puts the time and a request id at the top of its prompt
DOMAINS = ("demo", "lending", "prior_auth", "it_support")


LAUNCH = ("next-model", {
    "provider": "provider-d", "approved_for_customer_data": True,
    "prices": {"input": 1.00, "cached": 0.10, "output": 5.00},
})  # fmt: skip


def run_case(http, token: str, scenario, n: int, seed: int = 0) -> dict:
    """One case through the gateway, exactly as an outside agent would send it."""
    case = scenario.make(n, seed)

    def complete(body):
        headers = {"authorization": f"Bearer {token}", "x-agent-id": scenario.agent}
        r = http.post("/v1/chat/completions", json=body, headers=headers)
        r.raise_for_status()
        return r.json()

    scenario.run(case, complete, lambda: time.strftime("%H:%M:%S"), QUIRKS)
    return case


def scenario_of(domain: str):
    return import_module(f"adapters.{domain}").scenario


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
    scenario = scenario_of(settings.domain)
    engine = p.live_engine()
    # Thirty days pass in a minute here, so nothing waits. The running demo uses the real pace.
    engine.failover.cooldown = engine.failover.return_step_s = 0.0
    engine.failover.start_rps = engine.failover.max_wait = 1000.0
    if outage:
        p.transport.outages.add("provider-a")
    tracker = Tracker(p.store, p.adapter, engine.counters)
    guards = Reviewer(p.store, p.adapter)
    guards.rulebook = p.rule_guards
    app = create_app(engine, tracker, guards, settings.gateway_token)
    http = TestClient(app)
    for n in numbers:
        run_case(http, settings.gateway_token, scenario, n)
    if outage:  # one more ticket finds the provider back
        p.transport.outages.clear()
        run_case(http, settings.gateway_token, scenario, max(numbers) + 1)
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
    ids = {scenario_of(p.settings.domain).case_id(n) for n in range(first, first + count)}
    rows = p.store.rows(sa.select(run.c.run_id, run.c.task_id, task.c.external_id)
                        .join(task, task.c.task_id == run.c.task_id).where(run.c.kind == "live"))  # fmt: skip
    with p.store.engine.begin() as c:
        for r in rows:
            if r["external_id"] in ids:
                at = now() - timedelta(days=rng.uniform(until, days_ago), seconds=rng.uniform(0, 60))
                c.execute(run.update().where(run.c.run_id == r["run_id"]).values(started_at=at, updated_at=at))
                c.execute(task.update().where(task.c.task_id == r["task_id"]).values(captured_at=at))
                c.execute(hold.update().where(hold.c.run_id == r["run_id"]).values(at=at, decided_at=at))


def _relax(path: Path) -> None:
    """A tenth of the tasks can't support the usual limits."""
    rules = yaml.safe_load(path.read_text())
    loose = {"min_paired_tasks": 1, "non_inferiority_margin": 0.2, "severe_margin": 0.2}
    path.write_text(yaml.safe_dump(rules | loose))


def seed(settings: Settings, processes: int = 4, scale: float = 1.0, say=print) -> None:
    from console import business, helpdesk_sim
    from gate.cli import save_report
    from gate.gate import approve, decide, freeze, load_policy
    from gateway.tracker import PLAIN
    from optimize.modelday import news
    from optimize.suggest import suggest, try_out
    from optimize.waste import analyse, traces_for
    from replay.capture import promote
    from replay.evaluate import evaluate

    p = Platform(settings)
    desk = helpdesk_sim.open_desk(Path(settings.catalog).parent)
    decision = p.adapter.domain.decision
    scenario, name = scenario_of(settings.domain), settings.domain
    if scale < 1:
        _relax(Path(settings.screen_policy))
        _relax(Path(settings.release_policy))
    news(p)  # takes stock of the catalog
    dev, test = int(200 * scale), int(1000 * scale)
    first_batch = dev + test + int(40 * scale)
    say(f"1/6  {first_batch} cases go through the gateway, with the agent as it is")
    _live(settings, 0, first_batch, processes)
    _spread(p, 0, first_batch, 30, 8)
    helpdesk_sim.close_cases(desk, (scenario.outcome_row(scenario.make(n)) for n in range(first_batch)), decision)
    helpdesk_sim.connect(p)
    promote(p.store, p.adapter, idle_s=0)
    freeze(p.store, f"{name}-test", name, "test", test)
    freeze(p.store, f"{name}-dev", name, "dev", dev)

    say("2/6  finding waste, and trying each fix on the development set")
    found = analyse(traces_for(p.store, f"{name}-dev"), p.catalog, p.adapter)
    save_report(p, found)
    configs, _ = suggest(found, p.catalog, p.adapter, "fix")

    def on_dev(cfg):
        return evaluate(p, f"{name}-dev", cfg, 3, processes)

    policy = load_policy(Path(settings.screen_policy))
    best = try_out(p.store, configs, on_dev(PLAIN), policy, "fix", on_dev)["best"]
    if best is None:
        raise RuntimeError("no fix passed on the development set")

    say(f"3/6  the best combination ({best.config_id}) on the frozen test set, once")
    policy = load_policy(Path(settings.release_policy))
    base = evaluate(p, f"{name}-test", PLAIN, 3, processes)
    release = decide(p.store, base, evaluate(p, f"{name}-test", best, 3, processes), policy)

    say("4/6  a backup model on another provider, and a harmful prompt change, on the same tasks")
    backup = Config(config_id="backup-large-model-b", model="large-model-b",
                    description="Use large-model-b, from another provider, for every step.")  # fmt: skip
    decide(p.store, base, evaluate(p, f"{name}-test", backup, 3, processes), policy)
    harmful = best.model_copy(update={
        "config_id": "shorter-prompt", "prompts": {scenario.harmful + "\n": ""},
        "description": "Shorten the prompt by removing a rule that looked redundant."})  # fmt: skip
    decide(p.store, base, evaluate(p, f"{name}-test", harmful, 3, processes), policy)
    if release["result"] != "ship":
        say("     the gate blocked it, so the agent stays as it is")
    else:
        approve(p.store, release["decision_id"], "simulated approver")

    later = int(300 * scale)
    say(f"5/6  {later} more cases, now with whatever is live")
    _live(settings, first_batch, later, processes)
    _spread(p, first_batch, later, 7.5, 0.1)
    down = first_batch + later
    say("6/6  an outage at provider-a")
    _live_batch(settings, list(range(down, down + 24)), outage=True)
    _spread(p, down, 25, 3.02, 3.0)
    begin = now() - timedelta(days=3.02)
    p.store.write(incident.update().values(opened_at=begin, closed_at=begin + timedelta(minutes=29)))
    late = range(first_batch, down + 25)  # some outcomes are always still to come
    helpdesk_sim.close_cases(desk, (scenario.outcome_row(scenario.make(n)) for n in late if n % 5), decision)
    helpdesk_sim.complain(desk, [scenario.case_id(n) for n in late if n % 5 == 0][:6])
    helpdesk_sim.connect(p)
    # Invented figures, so that the business screens have something to work with.
    business.save(p, business.Inputs(hourly_cost=40, minutes_per_case=9, minutes_per_review=2, minutes_per_rework=15,
                                     cost_per_severe_error=150, cases_per_month=50_000, fee_per_month=2_000,
                                     platform_per_month=300), "simulated finance team")  # fmt: skip


# -- while it runs -------------------------------------------------------------------------


class Traffic:
    """New tickets keep arriving over real HTTP, so there is something to watch and to decide."""

    def __init__(self, url: str, token: str, outages: set[str], scenario, every_s: float = 2):
        self.outages, self.scenario, self.every = outages, scenario, every_s
        self.http = httpx.Client(base_url=url, timeout=900)
        self.token, self.seed = token, int(time.time()) % 10**6 + 100
        self.pool = ThreadPoolExecutor(12)

    def replay(self, settings: Settings) -> None:
        """What `agenteval worker` does in a real deployment."""
        from replay.evaluate import work

        threading.Thread(target=lambda: work(Platform(settings), None, 3), daemon=True, name="demo-replay").start()

    def watch(self, p: Platform) -> None:
        from optimize import ops

        def loop():
            while True:
                try:
                    ops.watch(p)
                except Exception as e:
                    print(f"daily watch: {type(e).__name__}")
                time.sleep(60)

        threading.Thread(target=loop, daemon=True, name="demo-watch").start()

    def cloud(self, folder: Path) -> None:
        """A simulated neocloud on a port of its own, reached over HTTP like a real one."""
        import uvicorn

        from adapters.neocloud_sim import create_cloud

        key = os.environ.setdefault("DEMO_CLOUD_KEY", secrets.token_urlsafe(16))
        app = create_cloud(folder / "neocloud", key, training_s=8)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
        threading.Thread(target=server.run, daemon=True, name="demo-cloud").start()
        while not server.started:
            time.sleep(0.05)
        os.environ["DEMO_CLOUD_URL"] = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/v1"

    def own_models(self, settings: Settings) -> None:
        from optimize import moves, specialist

        def loop():
            p = Platform(settings)
            while True:
                try:
                    specialist.advance(p, 4)
                    moves.advance(p, 4)
                except Exception as e:
                    print(f"own models: {type(e).__name__}")
                time.sleep(3)

        threading.Thread(target=loop, daemon=True, name="demo-own-models").start()

    def launch(self, settings: Settings) -> None:
        """A provider releases a model, and someone adds it to the catalog. The rest happens by itself."""
        path = Path(settings.catalog)
        rules = yaml.safe_load(path.read_text())
        if LAUNCH[0] in rules["models"]:
            raise Refused(f"{LAUNCH[0]} has already been launched")
        rules["models"][LAUNCH[0]] = {**LAUNCH[1], "base_url": f"sim:{settings.domain}"}
        path.write_text(yaml.safe_dump(rules, sort_keys=False))

        def work():
            from optimize.modelday import check

            check(Platform(settings), 4)

        threading.Thread(target=work, daemon=True, name="demo-model-day").start()

    def set_outage(self, provider: str, down: bool) -> None:
        (self.outages.add if down else self.outages.discard)(provider)

    def one(self, n: int) -> None:
        try:
            ticket = run_case(self.http, self.token, self.scenario, n, self.seed)
            time.sleep(20)  # the verified outcome comes later than the answer
            self.http.post(
                "/v1/outcomes",
                json=[self.scenario.outcome_row(ticket)],
                headers={"authorization": f"Bearer {self.token}"},
            )
        except httpx.HTTPError as e:
            print(f"ticket {n}: {e}")

    def start(self) -> None:
        def loop():
            for n in range(10**6):
                self.pool.submit(self.one, n)
                time.sleep(self.every)

        threading.Thread(target=loop, daemon=True, name="demo-traffic").start()


def make_settings(folder: Path, domain: str = "demo") -> tuple[Settings, dict[str, str]]:
    """Keys are made once and kept in the folder, readable by its owner only."""
    folder.mkdir(parents=True, exist_ok=True)
    kept = folder / "secrets.json"
    if not kept.exists():
        roles = ("executive", "reviewer", "approver", "admin")
        made = {"data_key": Fernet.generate_key().decode(), "gateway_token": secrets.token_urlsafe(24),
                "domain": domain, "users": {r: secrets.token_urlsafe(24) for r in roles}}  # fmt: skip
        with os.fdopen(os.open(kept, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            json.dump(made, f)
        for name, source in (("catalog", f"configs/{domain}/catalog"), ("screen", "policies/dev"),
                             ("release", "policies/noisy-agent")):  # fmt: skip
            shutil.copy(ROOT / (source + ".yaml"), folder / (name + ".yaml"))
        shutil.copy(ROOT / "policies" / "ops.yaml", folder / "ops.yaml")
        # Looser than a real contract, because the quick demo has only 100 test tasks.
        (folder / "acceptance.yaml").write_text("{min_success: 0.95, max_severe_rate: 0.03, min_tasks: 100}")
        (folder / "neoclouds.yaml").write_text(yaml.safe_dump({"clouds": {"simulated-neocloud": {
            "base_url": "${DEMO_CLOUD_URL}", "api_key_env": "DEMO_CLOUD_KEY", "approved_for_customer_data": True, "base_models": {
                "open-model-8b": {"train_usd_per_million": 0.5, "usd_per_hour": 2.5, "gpu_tokens_per_s": 4000,
                                  "prices": {"input": 0.1, "cached": 0.1, "output": 0.1}}}}}}))  # fmt: skip
        # Stages of minutes, not days, so that there is something to watch.
        quick = {"stages": [0.2, 0.5], "min_verified": 6, "min_hours": 0, "margin": 0.6}
        (folder / "rollout.yaml").write_text(yaml.safe_dump(quick))
    s = json.loads(kept.read_text())
    if s.get("domain", "demo") != domain:
        raise SystemExit(f"{folder} holds the {s.get('domain', 'demo')} demo; choose another folder")
    return Settings(
        database_url=f"sqlite:///{(folder / 'demo.db').resolve()}", blobs=str((folder / "blobs").resolve()),
        data_key=s["data_key"], domain=domain, catalog=str(folder / "catalog.yaml"),
        gateway_token=s["gateway_token"], hold_wait_s=600, model_day_budget=1000,
        screen_policy=str(folder / "screen.yaml"), release_policy=str(folder / "release.yaml"),
        rollout_policy=str(folder / "rollout.yaml"), ops_policy=str(folder / "ops.yaml"),
        neoclouds=str(folder / "neoclouds.yaml"), acceptance_policy=str(folder / "acceptance.yaml"),
    ), s["users"]  # fmt: skip


def build(settings: Settings, tokens: dict[str, str], url: str):
    from console import helpdesk_sim
    from console.app import _digest, create_console
    from gateway import keeper

    helpdesk_sim.open_desk(Path(settings.catalog).parent)
    p = Platform(settings)
    gateway, engine, *_ = p.gateway()
    keeper.start(p, engine)
    traffic = Traffic(url, settings.gateway_token, p.transport.outages, scenario_of(settings.domain))
    users = [{"name": f"Demo {r}", "role": r, "token_sha256": _digest(t)} for r, t in tokens.items()]
    app = create_console(p, users, secure=False, demo=traffic)
    app.mount("/", gateway)
    traffic.watch(p)
    traffic.cloud(Path(settings.catalog).parent)
    traffic.own_models(settings)
    # Actions left waiting by an earlier session have nobody waiting for the answer any more.
    p.store.write(hold.update().where(hold.c.status == "pending").values(status="expired"))
    p.store.write(incident.update().where(incident.c.closed_at.is_(None)).values(closed_at=now()))
    return app, traffic


def main(folder: Path, port: int, processes: int, quick: bool, domain: str) -> None:
    import uvicorn

    settings, tokens = make_settings(folder, domain)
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

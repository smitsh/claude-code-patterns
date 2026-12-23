"""Drills on a simulated clock: outages, bursts and throttling at tens of calls a second."""

import heapq
import random
from collections import Counter

import pytest

from core.config import Limits
from core.failover import Failover, NoCapacity
from core.store import incident
from tests.conftest import TOKEN, World


class Provider:
    """Answers 429 beyond its real limit, whatever the catalog believes."""

    def __init__(self, rps=1e9, down=(), fail_share=0.0):
        self.rps, self.down, self.fail_share, self.seen = rps, down, fail_share, []

    def status(self, t, rng):
        self.seen.append(t)
        if any(a <= t < b for a, b in self.down) or rng.random() < self.fail_share:
            return 503
        return 429 if sum(t - s <= 1 for s in self.seen[-1000:]) > self.rps else 200

    def peak(self, a=0, b=1e9):
        counts = Counter(int(t) for t in self.seen if a <= t < b)
        return max(counts.values(), default=0)


class Drill:
    def __init__(self, world, monkeypatch, providers, backups=("large-model-b",), limits=None, **kw):
        monkeypatch.setattr("core.failover.proven_models", lambda store: set(providers))
        models = world.p.catalog.models
        for name in providers:
            base = models.get(name) or models["large-model-b"]
            models[name] = base.model_copy(update={"limits": Limits(**(limits or {}).get(name, {})), "backups": []})
        models["large-model"] = models["large-model"].model_copy(update={"backups": list(backups)})
        self.t, self.providers, self.rng = 0.0, providers, random.Random(1)
        self.f = Failover(world.store, world.p.catalog, clock=lambda: self.t, rng=random.Random(2), **kw)
        self.done = []  # (arrived, finished, priority, model or None)

    def run(self, seconds, rps, priority=lambda i: "normal", key=lambda i: str(i)):
        events, n = [], 0
        for i in range(int(seconds * rps)):
            heapq.heappush(events, (i / rps, n := n + 1, "start", i, None))
        while events:
            self.t, _, what, i, job = heapq.heappop(events)
            if what == "start":
                job = (self.f.plan("large-model", key(i), 1000, priority(i)), self.t, priority(i))
            elif what != "wake":  # an answer
                self.f.report(what, status := self.providers[what].status(self.t, self.rng))
                if status == 200:
                    job[0].close()
                    self.done.append((job[1], self.t, job[2], what))
                    continue
            try:
                step = next(job[0])
            except (StopIteration, NoCapacity):
                self.done.append((job[1], self.t, job[2], None))
                continue
            n += 1
            nxt = (self.t + step, n, "wake", i, job) if isinstance(step, float) else (self.t + 0.3, n, step, i, job)
            heapq.heappush(events, nxt)
        return self

    def served(self, a=0, b=1e9, who=None):
        rows = [d for d in self.done if a <= d[0] < b and (who is None or d[2] == who)]
        return sum(d[3] is not None for d in rows) / len(rows)


def test_an_outage_does_not_stampede_the_backup(world, monkeypatch):
    backup = Provider(rps=40)
    d = Drill(world, monkeypatch, {"large-model": Provider(down=[(20, 80)]), "large-model-b": backup},
              limits={"large-model-b": {"requests_per_minute": 2400}}).run(200, 30)  # fmt: skip
    first = [Counter(int(t) for t in backup.seen)[s] for s in range(20, 60)]
    assert max(first[:3]) <= 12 and max(first[25:]) >= 25  # it starts low, then carries the load
    assert d.f.counters["throttled"] == 0
    assert d.served(20, 80) > 0.8 and d.served(130, 200) == 1
    down = [t for t in d.providers["large-model"].seen if 25 < t < 79]
    assert len(down) <= 3  # a failing provider is left alone apart from trial calls


def test_a_recovered_model_gets_its_tasks_back_in_steps(world, monkeypatch):
    main = Provider(down=[(10, 30)])
    Drill(world, monkeypatch, {"large-model": main, "large-model-b": Provider()}).run(220, 20)
    back = next(t for t in main.seen if t > 30)
    per_second = [len([t for t in main.seen if back + a < t < back + a + 25]) / 25 for a in (2, 32, 62, 95)]
    assert per_second[0] < 2.5 and per_second[1:] == pytest.approx([5, 10, 20], rel=0.3)
    assert world.rows(incident)[0]["closed_at"]


def test_a_relapse_waits_longer_each_time(world, monkeypatch):
    main = Provider(down=[(10, 600)])
    Drill(world, monkeypatch, {"large-model": main, "large-model-b": Provider()}).run(500, 5)
    trials = [t for t in main.seen if t > 15]
    gaps = [b - a for a, b in zip([10, *trials], trials, strict=False)]
    assert len(trials) <= 5 and all(b > a * 1.3 for a, b in zip(gaps, gaps[1:], strict=False))


def test_half_failing_counts_as_down(world, monkeypatch):
    d = Drill(world, monkeypatch, {"large-model": Provider(fail_share=0.65), "large-model-b": Provider()}).run(100, 20)
    assert len(d.providers["large-model"].seen) < 300 and d.served() > 0.94 and d.served(30) == 1


def test_throttling_slows_the_pace_and_overflows_to_the_backup(world, monkeypatch):
    main = Provider(rps=10)  # nobody told the gateway about this limit
    d = Drill(world, monkeypatch, {"large-model": main, "large-model-b": Provider()}).run(120, 25)
    assert d.served(20) > 0.99
    assert d.f.counters["throttled"] < 0.08 * 120 * 25
    assert not world.rows(incident)  # busy is not down
    assert len([x for x in d.done if x[3] == "large-model"]) > 0.4 * 10 * 120


def test_known_limits_are_never_exceeded(world, monkeypatch):
    main = Provider(rps=11)
    d = Drill(world, monkeypatch, {"large-model": main}, backups=(),
              limits={"large-model": {"requests_per_minute": 300}}).run(60, 20)  # fmt: skip
    assert d.f.counters["throttled"] == 0 and len(main.seen) <= 5 * 80 + 6
    refused = [x for x in d.done if x[3] is None]
    assert refused and all(x[1] - x[0] <= 15.6 for x in d.done)  # nobody waits for ever


def test_urgent_calls_go_first(world, monkeypatch):
    d = Drill(world, monkeypatch, {"large-model": Provider()}, backups=(),
              limits={"large-model": {"requests_per_minute": 600}}).run(
        60, 20, priority=lambda i: ("high", "normal", "low", "low")[i % 4])  # fmt: skip
    assert d.served(who="high") == 1 and d.served(who="normal") > 0.9 and d.served(who="low") < 0.3


def test_several_backups_share_the_load_and_tasks_stay_put(world, monkeypatch):
    b, c = Provider(rps=26), Provider(rps=13)
    d = Drill(world, monkeypatch, {"large-model": Provider(down=[(0, 999)]), "large-model-b": b, "third": c},
              backups=("large-model-b", "third"),
              limits={"large-model-b": {"requests_per_minute": 1200}, "third": {"requests_per_minute": 600}},
              ).run(120, 18, key=lambda i: str(i % 200))  # fmt: skip
    assert len(b.seen) / len(c.seen) == pytest.approx(2, rel=0.35)
    assert d.f.counters["throttled"] == 0 and d.served(40) > 0.97


def test_retries_stay_a_small_part_of_the_traffic(world, monkeypatch):
    main = Provider(down=[(0, 999)])
    Drill(world, monkeypatch, {"large-model": main}, backups=()).run(200, 20)
    assert len(main.seen) < 40


def test_refusals_say_when_to_come_back(db_url):
    w = World(db_url)
    m = w.p.catalog.models["large-model"]
    w.p.catalog.models["large-model"] = m.model_copy(update={"limits": Limits(requests_per_minute=1), "backups": []})
    w.engine.failover.max_wait = 0.05
    text = "Ticket TCK-9\nhi\nDisputed order: ORD-1\nRecent orders: ORD-2"
    body = {"model": "large-model", "messages": [{"role": "user", "content": text}]}
    assert w.ask(body).status_code == 200
    r = w.ask(body)
    assert r.status_code == 503 and int(r.headers["retry-after"]) >= 1 and r.json()["error"]["type"] == "capacity"
    s = w.http.post("/v1/chat/completions", json={**body, "stream": True}, headers={"authorization": f"Bearer {TOKEN}"})
    assert "capacity" in s.text or s.status_code == 503
    w.tracker.flush()
    w.store.engine.dispose()

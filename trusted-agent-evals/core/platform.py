"""Builds the parts of one deployment from its settings. One customer per deployment."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from adapters.base import DomainAdapter, open_adapter
from core.blobs import open_blobs
from core.config import Catalog
from core.engine import Engine
from core.failover import Failover
from core.store import Store
from core.transport import Transport

log = logging.getLogger("platform")
POLICIES = Path(__file__).parent.parent / "policies"


@dataclass
class Settings:
    database_url: str
    blobs: str  # folder, s3://bucket/prefix, or memory:
    data_key: str
    domain: str  # demo, claims, or a path to domain.yaml
    catalog: str
    gateway_token: str = ""
    oidc_config: str = ""  # path to the YAML file for single sign-on
    console_users: str = ""  # path to the YAML file of who may sign in
    retention_days: int = 90
    hold_wait_s: float = 60
    judge_model: str = ""
    judge_rubric: str = ""
    model_day_budget: float = 0.0  # USD that one new-model test may cost; 0 turns the automatic tests off
    screen_policy: str = str(POLICIES / "dev.yaml")
    rollout_policy: str = str(POLICIES / "rollout.yaml")
    neoclouds: str = str(POLICIES / "neoclouds.yaml")
    acceptance_policy: str = str(POLICIES / "acceptance.yaml")
    ops_policy: str = str(POLICIES / "ops.yaml")
    gateway_replicas: int = 1  # gateway processes that share the providers' limits
    max_wait_s: float = 15.0  # how long a call may wait for room before it is refused
    failover_start_rps: float = 5.0  # first pace of calls that move to a backup; it doubles every 10 seconds
    release_policy: str = str(POLICIES / "default.yaml")

    @classmethod
    def from_env(cls) -> Settings:
        missing = [k for k in ("DATABASE_URL", "BLOBS", "DATA_KEY", "DOMAIN", "CATALOG") if not os.environ.get(k)]
        if missing:
            raise SystemExit("not set: " + ", ".join(missing))
        values = {k: os.environ[k.upper()] for k in cls.__dataclass_fields__ if os.environ.get(k.upper())}
        kinds = {"retention_days": int, "hold_wait_s": float, "model_day_budget": float, "gateway_replicas": int,
                 "max_wait_s": float, "failover_start_rps": float}  # fmt: skip
        for k, kind in kinds.items():
            if k in values:
                values[k] = kind(values[k])
        return cls(**values)

    def env(self) -> dict[str, str]:
        return {k.upper(): str(getattr(self, k)) for k in self.__dataclass_fields__ if getattr(self, k) != ""}


class Platform:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.blobs = open_blobs(settings.blobs, settings.data_key)
        self.store = Store(settings.database_url, self.blobs, settings.retention_days)
        self.catalog = self._read_catalog()
        self.adapter: DomainAdapter = open_adapter(settings.domain, self.store)
        self.transport = Transport()
        self._spent: tuple[float, Any, dict[str, float]] = (-1e9, None, {})
        self.refresh_judge()

    def _read_catalog(self) -> Catalog:
        """The file, plus the models that were trained for this deployment."""
        import sqlalchemy as sa

        from core.store import specialist

        found = yaml.safe_load(Path(self.settings.catalog).read_text())
        rows = self.store.rows(sa.select(specialist.c.name, specialist.c.record))
        own = {r["name"]: r["record"]["entry"] for r in rows if r["record"].get("entry")}
        # One whose backup has left the catalog goes with it, rather than making the whole catalog unreadable.
        own = {k: v for k, v in own.items() if all(b in found["models"] for b in v["backups"])}
        return Catalog.model_validate({**found, "models": {**own, **found["models"]}})

    def reload_catalog(self) -> None:
        """Pick up an edited catalog while running. A file with a mistake in it changes nothing."""
        try:
            fresh = self._read_catalog()
        except (OSError, ValueError, yaml.YAMLError):
            log.exception("the catalog could not be read; keeping the previous one")
            return
        models = self.catalog.models
        models.update(fresh.models)
        for name in set(models) - set(fresh.models):
            models.pop(name)

    def refresh_judge(self) -> None:
        """Grade with the approved rulebook, and with a judge if one is set up.

        The judge reads JUDGE_RUBRIC if that is set, and otherwise the rubric that was approved last.
        """
        from graders import rulebook

        book = rulebook.current(self)
        rules = [rulebook.RulebookGrader(book["rules"])] if book else []
        if not self.settings.judge_model:
            self.adapter.extra_graders = rules
            return
        from graders import rubric
        from graders.judge import JudgeGrader

        approved = None if self.settings.judge_rubric else rubric.current(self)
        if self.settings.judge_rubric:
            text = Path(self.settings.judge_rubric).read_text()
        elif approved:
            text = rubric.as_text(approved["criteria"])
        else:
            self.adapter.extra_graders = rules
            return
        self.adapter.extra_graders = [
            *rules,
            JudgeGrader(self.store, self.catalog, self.transport, self.settings.judge_model, text,
                        not_for_calibration=approved["read_tasks"] if approved else None,
                        domain=self.adapter.name)
        ]  # fmt: skip

    def check_budget(self, agent: str | None) -> None:
        """Refuse a new task once a hard daily budget is used up. Sums are at most ten seconds old."""
        from gateway.tracker import OverBudget
        from optimize import ops

        at, policy, spent = self._spent
        if time.monotonic() - at > 10:
            policy = ops.load(self.settings.ops_policy)
            spent = ops.spent_today(self.store, self.adapter.name) if policy.budgets else {}
            self._spent = (time.monotonic(), policy, spent)
        for name, b in policy.budgets.items():
            used = sum(spent.values()) if name == "*" else spent.get(name, 0.0) if name == (agent or "unnamed") else 0.0
            if b.hard and used >= b.usd_per_day:
                raise OverBudget(
                    f"today's budget of ${b.usd_per_day:,.2f} for {'all agents' if name == '*' else name} is used up"
                )

    def rule_guards(self):
        from graders import rulebook

        book = rulebook.current(self)
        return rulebook.guards(self.adapter.domain, book["rules"]) if book else []

    @property
    def simulated(self) -> bool:
        return any(m.base_url.startswith("sim:") for m in self.catalog.models.values())

    def replay_engine(self) -> Engine:
        return Engine(self.catalog, self.transport, self.store.cipher.mac)

    def live_engine(self) -> Engine:
        s = self.settings
        failover = Failover(self.store, self.catalog, replicas=s.gateway_replicas, max_wait_s=s.max_wait_s,
                            start_rps=s.failover_start_rps)  # fmt: skip
        return Engine(self.catalog, self.transport, self.store.cipher.mac, failover=failover)

    def gateway(self):
        """(app, engine, tracker, guards)"""
        from gateway.app import create_app
        from gateway.guard import Guards
        from gateway.tracker import Tracker

        if len(self.settings.gateway_token) < 16:
            raise SystemExit("GATEWAY_TOKEN must be set, with at least 16 characters")
        engine = self.live_engine()
        tracker = Tracker(self.store, self.adapter, engine.counters)
        tracker.over_budget = self.check_budget
        guards = Guards(self.store, self.adapter, self.settings.hold_wait_s)
        guards.rulebook = self.rule_guards
        return create_app(engine, tracker, guards, self.settings.gateway_token), engine, tracker, guards

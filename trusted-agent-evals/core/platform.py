"""Builds the parts of one deployment from its settings. One customer per deployment."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml

from adapters.base import DomainAdapter, open_adapter
from core.blobs import open_blobs
from core.config import Catalog
from core.engine import Engine
from core.failover import Failover
from core.store import Store
from core.transport import Transport


@dataclass
class Settings:
    database_url: str
    blobs: str  # folder, s3://bucket/prefix, or memory:
    data_key: str
    domain: str  # demo, claims, or a path to domain.yaml
    catalog: str
    gateway_token: str = ""
    console_users: str = ""  # path to the YAML file of who may sign in
    retention_days: int = 90
    hold_wait_s: float = 60
    judge_model: str = ""
    judge_rubric: str = ""

    @classmethod
    def from_env(cls) -> Settings:
        missing = [k for k in ("DATABASE_URL", "BLOBS", "DATA_KEY", "DOMAIN", "CATALOG") if not os.environ.get(k)]
        if missing:
            raise SystemExit("not set: " + ", ".join(missing))
        values = {k: os.environ[k.upper()] for k in cls.__dataclass_fields__ if os.environ.get(k.upper())}
        for k, kind in (("retention_days", int), ("hold_wait_s", float)):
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
        self.catalog = Catalog.model_validate(yaml.safe_load(Path(settings.catalog).read_text()))
        self.adapter: DomainAdapter = open_adapter(settings.domain, self.store)
        self.transport = Transport()
        if settings.judge_model:
            from graders.judge import JudgeGrader

            rubric = Path(settings.judge_rubric).read_text()
            self.adapter.extra_graders.append(
                JudgeGrader(self.store, self.catalog, self.transport, settings.judge_model, rubric)
            )

    @property
    def simulated(self) -> bool:
        return any(m.base_url.startswith("sim:") for m in self.catalog.models.values())

    def replay_engine(self) -> Engine:
        return Engine(self.catalog, self.transport, self.store.cipher.mac)

    def live_engine(self) -> Engine:
        return Engine(self.catalog, self.transport, self.store.cipher.mac, failover=Failover(self.store, self.catalog))

    def gateway(self):
        """(app, engine, tracker, guards)"""
        from gateway.app import create_app
        from gateway.guard import Guards
        from gateway.tracker import Tracker

        if len(self.settings.gateway_token) < 16:
            raise SystemExit("GATEWAY_TOKEN must be set, with at least 16 characters")
        engine = self.live_engine()
        tracker = Tracker(self.store, self.adapter, engine.counters)
        guards = Guards(self.store, self.adapter, self.settings.hold_wait_s)
        return create_app(engine, tracker, guards, self.settings.gateway_token), engine, tracker, guards

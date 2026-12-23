"""An agent change, written down: model, prompts, context rules, routing rules, cache options."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import date
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Compaction(Strict):
    """Replace old tool results with a short reference, only when that beats the cached prefix it breaks."""

    after_calls: int = 5  # a result becomes stale once it has been resent this often
    expected_calls_per_task: int
    steps: list[str] = []  # limit to these steps; empty means any


class ContextRules(Strict):
    section_order: list[str] = []  # XML-style sections of the system prompt to put first, in this order
    volatile_patterns: list[str] = []  # system-prompt lines to move to the end of the request
    sort_tools: bool = False  # also sorts the keys of JSON tool results
    # Fields are per tool, not per step: a different cut on each step would rewrite history and lose the cache.
    tool_fields: dict[str, list[str]] = {}
    compaction: Compaction | None = None

    @field_validator("volatile_patterns")
    @classmethod
    def _compiles(cls, v: list[str]) -> list[str]:
        for p in v:
            re.compile(p)
        return v


class Conflict(Strict):
    field: str
    tool: str
    path: str


class Validator(Strict):
    required: list[str] = []
    conflicts: list[Conflict] = []


class RoutingRules(Strict):
    small_model: str
    # Groups of step types. A group stays on one model for the whole task, so it keeps its cache.
    small_steps: dict[str, list[str]]
    models: dict[str, str] = {}  # a group that has a model of its own
    validators: dict[str, Validator] = {}


class CacheRules(Strict):
    affinity: bool = False  # sends prompt_cache_key, so one task stays on one cache
    retention: str | None = None  # sends prompt_cache_retention, where the provider offers it


class Config(Strict):
    config_id: str
    description: str = ""
    model: str | None = None  # replaces the model the agent asks for
    prompts: dict[str, str] = {}  # exact text in the system prompt -> replacement
    context: ContextRules = ContextRules()
    routing: RoutingRules | None = None
    cache: CacheRules = CacheRules()
    agent: dict[str, Any] = {}  # passed to the adapter, for changes that live in agent code

    @property
    def content(self) -> dict[str, Any]:
        return self.model_dump(exclude={"config_id", "description"})

    @property
    def hash(self) -> str:
        return hashlib.sha256(json.dumps(self.content, sort_keys=True).encode()).hexdigest()

    @property
    def changes_requests(self) -> bool:
        plain = Config(config_id="", agent=self.agent)
        return self.content != plain.content


class Prices(Strict):
    """USD per million tokens."""

    input: float
    cached: float
    output: float
    cache_write: float | None = None  # set it if the provider charges more than `input` for writes

    @property
    def uncached(self) -> float:
        return self.input if self.cache_write is None else self.cache_write

    def cost(self, input_tokens: float, cached_tokens: float, output_tokens: float) -> float:
        fresh = input_tokens - cached_tokens
        return (fresh * self.uncached + cached_tokens * self.cached + output_tokens * self.output) / 1e6

    def of(self, usage: dict[str, Any] | None) -> float:
        u = usage or {}
        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        return self.cost(u.get("prompt_tokens") or 0, cached, u.get("completion_tokens") or 0)


class Limits(Strict):
    """What the provider allows this account. Unset: no known limit; a 429 still slows calls down."""

    requests_per_minute: float | None = Field(None, gt=0)
    tokens_per_minute: float | None = Field(None, gt=0)


class Model(Strict):
    base_url: str  # OpenAI-compatible, or sim:<adapter>; ${VARS} are read from the environment
    api: Literal["chat", "messages"] = "chat"  # messages: Anthropic's own API, needed for its prompt cache
    api_key_env: str | None = None
    provider: str  # who runs it; a backup has to be someone else
    approved_for_customer_data: bool = False
    timeout_s: float = 60
    backups: list[str] = []  # share its tasks when this model fails
    limits: Limits = Limits()
    retires_on: date | None = None  # the day its provider switches it off, if announced
    allow_unproven_backups: bool = False  # true: accept a backup that has not passed the gate
    prices: Prices
    size: Literal["large", "small"] = "large"
    served_as: str | None = None  # its name at the provider, if that differs
    outputs_may_train: bool = False  # true once legal has confirmed that its terms allow training on its answers

    @property
    def url(self) -> str:
        url = os.path.expandvars(self.base_url).rstrip("/")
        if "$" in url:
            raise RuntimeError(f"{self.base_url} is not set")
        return url


class Catalog(Strict):
    models: dict[str, Model] = Field(min_length=1)

    @model_validator(mode="after")
    def _backups_help(self) -> Catalog:
        for name, m in self.models.items():
            for b in m.backups:
                if b not in self.models:
                    raise ValueError(f"{name}: backup {b!r} is not in the catalog")
                if self.models[b].provider == m.provider:
                    raise ValueError(f"{name}: backup {b!r} is on the same provider and would go down with it")
        return self

    def approved(self, name: str) -> Model:
        model = self.models.get(name)
        if model is None:
            raise UnknownModel(f"model {name!r} is not in the catalog")
        if not model.approved_for_customer_data:
            raise UnknownModel(f"model {name!r} is not approved for customer data")
        return model


class UnknownModel(ValueError):
    pass


def step_matches(pattern: str, step_type: str) -> bool:
    """'extract' matches 'extract' and 'extract.policy'."""
    return step_type == pattern or step_type.startswith(pattern + ".")


def load_config(path: Path, catalog: Catalog | None = None) -> Config:
    cfg = Config.model_validate(yaml.safe_load(Path(path).read_text()))
    if catalog:
        own = [cfg.routing.small_model, *cfg.routing.models.values()] if cfg.routing else []
        for name in (cfg.model, *own):
            if name:
                catalog.approved(name)
    return cfg


def dump_config(cfg: Config, path: Path) -> None:
    Path(path).write_text(yaml.safe_dump(cfg.model_dump(exclude_defaults=True), sort_keys=False, width=110))

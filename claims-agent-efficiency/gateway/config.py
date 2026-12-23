"""Versioned rule files. A config is immutable: changing a rule means adding a new version."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Compaction(Strict):
    """Replace old tool outputs with a stub, only when it pays for the cached prefix it breaks."""

    steps: list[str]  # only on these steps: ones that no longer need raw tool outputs
    keep_last_messages: int = 2
    expected_calls_per_task: int


class ContextRules(Strict):
    section_order: list[str] = []  # XML-style tags in the system prompt, hoisted in this order
    volatile_patterns: list[str] = []  # system-prompt lines to move to the end of the request
    sort_tools: bool = False
    # Fields are per tool, not per step: a different cut on each step would rewrite history and
    # throw away the cached prefix this rule is meant to protect.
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
    subtasks: dict[str, list[str]]  # sub-task -> step types; a sub-task stays on one model
    small_subtasks: list[str]
    validators: dict[str, Validator] = {}

    @model_validator(mode="after")
    def _safe(self) -> RoutingRules:
        for name in self.small_subtasks:
            if name not in self.subtasks:
                raise ValueError(f"unknown sub-task {name!r}")
            if any(step_matches("recommend", s) for s in self.subtasks[name]):
                raise ValueError("the recommend step must stay on the frontier model")
        return self


class Config(Strict):
    version: str
    description: str = ""
    mode: Literal["log_only", "optimize"]
    context: ContextRules = ContextRules()
    routing: RoutingRules | None = None

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.model_dump(), sort_keys=True).encode()).hexdigest()


class Prices(Strict):
    """USD per million tokens."""

    input: float
    cached: float
    output: float
    cache_write: float | None = None  # set it if the provider charges more than `input` for writes

    @property
    def uncached(self) -> float:
        return self.input if self.cache_write is None else self.cache_write

    def cost(self, input_tokens: int, cached_tokens: int, output_tokens: int) -> float:
        fresh = input_tokens - cached_tokens
        return (fresh * self.uncached + cached_tokens * self.cached + output_tokens * self.output) / 1e6


class Model(Strict):
    base_url_env: str
    api_key_env: str
    approved_for_claims_data: bool = False
    prices: Prices

    @property
    def base_url(self) -> str:
        url = os.environ.get(self.base_url_env)
        if not url:
            raise RuntimeError(f"{self.base_url_env} is not set")
        return url.rstrip("/")

    @property
    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "")


class Catalog(Strict):
    models: dict[str, Model]
    tools: dict[str, Literal["read", "write"]] = Field(default_factory=dict)

    def tool_kind(self, name: str) -> str:
        return self.tools.get(name, "write")  # unknown tools are assumed to have side effects


def step_matches(pattern: str, step_type: str) -> bool:
    """'extract' matches 'extract' and 'extract.policy'."""
    return step_type == pattern or step_type.startswith(pattern + ".")


def load_catalog(config_dir: Path) -> Catalog:
    return Catalog.model_validate(yaml.safe_load((Path(config_dir) / "catalog.yaml").read_text()))


def load_configs(config_dir: Path, catalog: Catalog) -> dict[str, Config]:
    configs: dict[str, Config] = {}
    for path in sorted((Path(config_dir) / "versions").glob("*.yaml")):
        cfg = Config.model_validate(yaml.safe_load(path.read_text()))
        if cfg.version != path.stem:
            raise ValueError(f"{path.name}: version is {cfg.version!r}, expected {path.stem!r}")
        check_config(cfg, catalog)
        configs[cfg.version] = cfg
    return configs


def check_config(cfg: Config, catalog: Catalog) -> None:
    if cfg.mode == "log_only" and (cfg.routing or cfg.context != ContextRules()):
        raise ValueError(f"{cfg.version}: a log_only config cannot carry rules")
    if cfg.routing:
        model = catalog.models.get(cfg.routing.small_model)
        if model is None:
            raise ValueError(f"{cfg.version}: {cfg.routing.small_model!r} is not in the catalog")
        if not model.approved_for_claims_data:
            raise ValueError(f"{cfg.version}: {cfg.routing.small_model!r} is not approved for claims data")

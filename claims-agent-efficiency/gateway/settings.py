"""Process settings, read from the environment once at startup."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    database_url: str
    trace_key: str  # Fernet key: encrypts prompts, responses, tool data and claim records
    gateway_token: str  # the agent's API key for this gateway
    admin_token: str  # configs, replays, outcomes
    review_token: str  # adjusters: blind review only, cannot read reports
    blob_dir: Path
    config_dir: Path
    retention_days: int = 90
    upstream_timeout_s: float = 120.0

    @staticmethod
    def from_env() -> Settings:
        def need(name: str) -> str:
            value = os.environ.get(name)
            if not value:
                raise SystemExit(f"{name} must be set (see .env.example)")
            return value

        s = Settings(
            database_url=need("DATABASE_URL"),
            trace_key=need("TRACE_KEY"),
            gateway_token=need("GATEWAY_TOKEN"),
            admin_token=need("ADMIN_TOKEN"),
            review_token=need("REVIEW_TOKEN"),
            blob_dir=Path(os.environ.get("BLOB_DIR", ROOT / "var" / "blobs")),
            config_dir=Path(os.environ.get("CONFIG_DIR", ROOT / "configs")),
            retention_days=int(os.environ.get("RETENTION_DAYS", "90")),
            upstream_timeout_s=float(os.environ.get("UPSTREAM_TIMEOUT_S", "120")),
        )
        if len({s.gateway_token, s.admin_token, s.review_token}) != 3:
            raise SystemExit("GATEWAY_TOKEN, ADMIN_TOKEN and REVIEW_TOKEN must differ")
        return s

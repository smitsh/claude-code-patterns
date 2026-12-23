"""Calls to model providers: OpenAI-compatible HTTP, or an adapter's simulator for sim: models."""

from __future__ import annotations

import importlib
import logging
import os
import threading
from typing import Any

import httpx

from core.config import Model

log = logging.getLogger("transport")


class Transport:
    def __init__(self, timeout: float = 120, http: httpx.Client | None = None):
        self.http = http or httpx.Client(timeout=timeout, limits=httpx.Limits(max_connections=200))
        self._sims: dict[str, Any] = {}
        self.outages: set[str] = set()  # simulated providers that are pretending to be down
        self._last = threading.local()

    @property
    def retry_after(self) -> float | None:
        """Seconds that the provider asked for in the last answer on this thread."""
        return getattr(self._last, "retry_after", None)

    def _note(self, r: httpx.Response | None) -> None:
        text = r.headers.get("retry-after", "") if r is not None else ""
        self._last.retry_after = float(text) if text.replace(".", "", 1).isdigit() else None

    def _headers(self, model: Model) -> dict[str, str]:
        key = os.environ.get(model.api_key_env or "", "")
        return {"authorization": f"Bearer {key}"} if key else {}  # "Bearer " alone is an illegal header

    def sim(self, url: str) -> Any:
        name = url.removeprefix("sim:")
        if name not in self._sims:
            self._sims[name] = importlib.import_module(f"adapters.{name}.model").provider()
        return self._sims[name]

    def complete(self, model: Model, body: dict[str, Any], now: float) -> tuple[int, dict[str, Any]]:
        self._note(None)
        url = model.url
        if url.startswith("sim:"):
            if model.provider in self.outages:
                return 503, {"error": {"message": "simulated outage", "type": "upstream_error"}}
            return 200, self.sim(url).complete(body, now)
        try:
            r = self.http.post(f"{url}/chat/completions", json=body, headers=self._headers(model),
                               timeout=model.timeout_s)  # fmt: skip
            self._note(r)
            return r.status_code, r.json()
        except httpx.HTTPError as e:
            log.warning("model %s failed: %s", body.get("model"), type(e).__name__)
            return 502, {"error": {"message": "model provider unavailable", "type": "upstream_error"}}
        except ValueError:
            return 502, {"error": {"message": "model provider sent no JSON", "type": "upstream_error"}}

    def stream(self, model: Model, body: dict[str, Any], now: float):
        """Yield (status, line) for a streamed call; lines are raw server-sent events."""
        self._note(None)
        url = model.url
        if url.startswith("sim:"):
            if model.provider in self.outages:
                yield 503, "simulated outage"
                return
            from core.stream import to_events

            plain = {k: v for k, v in body.items() if k not in ("stream", "stream_options")}
            for line in to_events(self.sim(url).complete(plain, now), include_usage=True):
                yield 200, line
            return
        with self.http.stream("POST", f"{url}/chat/completions", json=body, headers=self._headers(model),
                              timeout=model.timeout_s) as r:  # fmt: skip
            self._note(r)
            if r.status_code != 200:
                yield r.status_code, r.read().decode()
                return
            for line in r.iter_lines():
                if line:
                    yield 200, line

"""Calls to model providers: OpenAI-compatible HTTP, or an adapter's simulator for sim: models."""

from __future__ import annotations

import importlib
import json
import logging
import os
import threading
from typing import Any

import httpx

from core.config import Model
from core.dialects import Unsupported, ask_messages, heard_events, heard_messages

log = logging.getLogger("transport")


def _ask(model: Model, body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if model.served_as:
        body = {**body, "model": model.served_as}
    return ("messages", ask_messages(body)) if model.api == "messages" else ("chat/completions", body)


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
        if model.api == "messages":
            return {"anthropic-version": "2023-06-01"} | ({"x-api-key": key} if key else {})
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
            path, sent = _ask(model, body)
            r = self.http.post(f"{url}/{path}", json=sent, headers=self._headers(model), timeout=model.timeout_s)
            self._note(r)
            answer = r.json()
            return r.status_code, heard_messages(answer) if model.api == "messages" and r.status_code == 200 else answer
        except Unsupported as e:
            return 400, {"error": {"message": str(e), "type": "invalid_request_error"}}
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
        try:
            path, sent = _ask(model, body)
        except Unsupported as e:
            yield 400, json.dumps({"error": {"message": str(e), "type": "invalid_request_error"}})
            return
        headers = self._headers(model)
        with self.http.stream("POST", f"{url}/{path}", json=sent, headers=headers, timeout=model.timeout_s) as r:
            self._note(r)
            if r.status_code != 200:
                yield r.status_code, r.read().decode()
                return
            for line in heard_events(r.iter_lines()) if model.api == "messages" else r.iter_lines():
                if line:
                    yield 200, line

"""Send alerts and a few numbers to the tools that a team already watches. No customer data is in either."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from typing import Any

import httpx

log = logging.getLogger("send")
LEVELS = {"urgent": "error", "soon": "warning", "info": "info"}


def _env(name: str) -> str:
    return os.environ.get(name, "")


def _datadog(agent: str, alerts: list[Any], numbers: dict[str, float]):
    base, headers = (
        f"https://api.{_env('DATADOG_SITE') or 'datadoghq.com'}/api",
        {"dd-api-key": _env("DATADOG_API_KEY")},
    )
    for a in alerts:
        yield f"{base}/v1/events", headers, {"title": a.title, "text": f"{a.detail} {a.action}", "alert_type": LEVELS[a.level],
                                             "aggregation_key": a.key, "tags": [f"agent:{agent}"]}  # fmt: skip
    at = int(time.time())
    yield f"{base}/v2/series", headers, {"series": [
        {"metric": f"agent_gateway.{k}", "type": 3, "points": [{"timestamp": at, "value": v}], "tags": [f"agent:{agent}"]}
        for k, v in numbers.items()]}  # fmt: skip


def _splunk(agent, alerts, numbers):
    url, headers = (
        f"{_env('SPLUNK_HEC_URL')}/services/collector/event",
        {"authorization": f"Splunk {_env('SPLUNK_HEC_TOKEN')}"},
    )
    for a in alerts:
        yield url, headers, {"sourcetype": "agent_gateway:alert", "event": {"agent": agent, "level": a.level, "title": a.title,
                                                                           "detail": a.detail, "action": a.action}}  # fmt: skip
    yield url, headers, {"sourcetype": "agent_gateway:numbers", "event": {"agent": agent, **numbers}}


def _newrelic(agent, alerts, numbers):
    url = f"https://insights-collector.newrelic.com/v1/accounts/{_env('NEW_RELIC_ACCOUNT')}/events"
    events = [{"eventType": "AgentGatewayAlert", "agent": agent, "level": a.level, "title": a.title} for a in alerts]
    yield (
        url,
        {"api-key": _env("NEW_RELIC_LICENSE_KEY")},
        [*events, {"eventType": "AgentGatewayNumbers", "agent": agent, **numbers}],
    )


def _pagerduty(agent, alerts, numbers):
    for a in alerts:
        if a.level == "urgent":  # nobody should be woken for the rest
            yield "https://events.pagerduty.com/v2/enqueue", {}, {
                "routing_key": _env("PAGERDUTY_ROUTING_KEY"), "event_action": "trigger", "dedup_key": f"{agent}:{a.key}",
                "payload": {"summary": f"{agent}: {a.title}", "source": "agent-gateway", "severity": "error"}}  # fmt: skip


def _slack(agent, alerts, numbers):
    if alerts:
        text = "\n".join(f"[{a.level}] {agent}: {a.title}. {a.action}" for a in alerts)
        yield _env("ALERT_WEBHOOK"), {}, {"text": text}


# variable that turns it on -> what it sends
TARGETS: dict[str, Callable] = {"DATADOG_API_KEY": _datadog, "SPLUNK_HEC_TOKEN": _splunk, "NEW_RELIC_LICENSE_KEY": _newrelic,
                                "PAGERDUTY_ROUTING_KEY": _pagerduty, "ALERT_WEBHOOK": _slack}  # fmt: skip


def send(agent: str, alerts: list[Any], numbers: dict[str, float], http: httpx.Client | None = None) -> list[str]:
    """Send to every target that is set up. Returns the ones that failed; a failure never stops the watch."""
    failed, http = [], http or httpx.Client(timeout=10)
    for variable, make in TARGETS.items():
        if not _env(variable):
            continue
        try:
            for url, headers, body in make(agent, alerts, numbers):
                http.post(url, headers=headers, json=body).raise_for_status()
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            log.warning("could not send to %s: %s", make.__name__.strip("_"), type(e).__name__)
            failed.append(make.__name__.strip("_"))
    return failed


def outlets() -> list[str]:
    """The tools that alerts go to at present."""
    names = {"DATADOG_API_KEY": "Datadog", "SPLUNK_HEC_TOKEN": "Splunk", "NEW_RELIC_LICENSE_KEY": "New Relic",
             "PAGERDUTY_ROUTING_KEY": "PagerDuty", "ALERT_WEBHOOK": "Slack"}  # fmt: skip
    return [names[k] for k in TARGETS if _env(k)]

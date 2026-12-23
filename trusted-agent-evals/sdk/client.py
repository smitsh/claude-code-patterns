"""Optional helpers for agents that can change a line of code. The gateway works without them.

agent = AgentEval("http://gateway:8000", token, agent_id="refunds-v3")
client.chat.completions.create(..., extra_headers=agent.headers(task_id="T-1"))
agent.outcome("TCK-0000123", {"decision": "refund"}, verified_by="qa-team")
"""

from __future__ import annotations

from typing import Any

import httpx


class AgentEval:
    def __init__(self, url: str, token: str, agent_id: str | None = None, http: httpx.Client | None = None):
        self.agent_id = agent_id
        self._http = http or httpx.Client(timeout=30)
        self._url, self._auth = url.rstrip("/"), {"authorization": f"Bearer {token}"}

    def headers(self, task_id: str | None = None, external_id: str | None = None,
                step_type: str | None = None) -> dict[str, str]:  # fmt: skip
        """Name things that the gateway would otherwise have to work out."""
        named = {
            "x-agent-id": self.agent_id,
            "x-task-id": task_id,
            "x-external-id": external_id,
            "x-step-type": step_type,
        }
        return {k: v for k, v in named.items() if v}

    def outcome(self, external_id: str, label: dict[str, Any], verified_by: str) -> dict[str, int]:
        row = {"external_id": external_id, "label": label, "verified_by": verified_by}
        r = self._http.post(f"{self._url}/v1/outcomes", json=[row], headers=self._auth)
        r.raise_for_status()
        return r.json()

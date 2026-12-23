"""Rerun one claim through the gateway under each config."""

from __future__ import annotations

import logging
import random
from collections.abc import Callable
from typing import Any, Protocol

import httpx

from eval.graders import grade
from gateway.config import Catalog
from gateway.store import Store
from replay.sandbox import ToolSandbox, UnrecordedRead

log = logging.getLogger("replay")
MAX_ATTEMPTS = 3


class Transient(Exception):
    """Worth retrying the claim."""


class AgentFailed(Exception):
    """The agent could not finish the claim. Agents raise this; it counts as a failed claim."""


class Complete(Protocol):
    def __call__(self, body: dict[str, Any], step_type: str) -> dict[str, Any]: ...


# agent(claim_input, complete, call_tool) -> {"recommendation": ..., "fields": {...}}
Agent = Callable[[dict[str, Any], Complete, Callable[[str, dict[str, Any]], Any]], dict[str, Any]]
# send(body, headers) -> (status, body)
Send = Callable[[dict[str, Any], dict[str, str]], tuple[int, dict[str, Any]]]


def http_send(base_url: str, admin_token: str, timeout: float = 300) -> Send:
    client = httpx.Client(timeout=timeout, headers={"authorization": f"Bearer {admin_token}"})

    def send(body, headers):
        try:
            r = client.post(f"{base_url}/v1/chat/completions", json=body, headers=headers)
            return r.status_code, r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise Transient(type(e).__name__) from e

    return send


class Runner:
    def __init__(self, store: Store, catalog: Catalog, agent: Agent, send: Send):
        self.store, self.catalog, self.agent, self.send = store, catalog, agent, send

    def run_next(self) -> bool:
        """Process one queued claim. Returns False when the queue is empty."""
        job = self.store.claim_job()
        if job is None:
            return False
        last = job["attempts"] >= MAX_ATTEMPTS
        try:
            tasks = self._run(job, last)
            self.store.finish_job(job["id"], job["attempts"], "done", **tasks)
        except Exception as e:
            if not isinstance(e, Transient):
                log.exception("claim %s failed", job["claim_id"])
            self.store.finish_job(job["id"], job["attempts"], "failed" if last else "queued")
        return True

    def _run(self, job: dict[str, Any], last: bool) -> dict[str, str]:
        replay = self.store.get_replay(job["replay_id"])
        record = self.store.get_claim(job["claim_id"])
        arms = [("candidate", replay["candidate"])]
        if replay["claim_set"] != "shadow":  # a shadow item's baseline already ran live
            arms.append(("baseline", replay["baseline"]))
            # Neither arm should always get the quieter provider.
            random.Random(f"{job['replay_id']}:{job['claim_id']}").shuffle(arms)
        done = {}
        for arm, version in arms:
            task_id = f"replay-{job['replay_id']}-{arm}-{job['claim_id']}-{job['attempts']}"
            salt = self.store.cipher.mac(f"salt:{job['replay_id']}:{arm}")[:12]
            self.store.create_task(task_id, job["claim_id"], version, job["replay_id"], arm, salt)
            self._run_arm(task_id, record, last)
            done[f"{arm}_task"] = task_id
        return done

    def _run_arm(self, task_id: str, record: dict[str, Any], last: bool) -> None:
        def complete(body, step_type):
            status, answer = self.send(body, {"x-task-id": task_id, "x-step-type": step_type})
            if status != 200:
                raise Transient(f"gateway answered {status}")
            return answer

        result: dict[str, Any] = {}
        try:
            result = self.agent(record["input"], complete, ToolSandbox(record, self.catalog)) or {}
        except UnrecordedRead as e:
            self.store.update_task(task_id, invalid_reason=f"unrecorded_read:{e}")
            return
        except Transient:
            if not last:
                raise
            self.store.update_task(task_id, invalid_reason="upstream_error")
            return
        except AgentFailed as e:
            log.info("agent failed on %s: %s", task_id, e)
        rec, fields = result.get("recommendation"), result.get("fields")
        g = grade(rec, fields, record["verified"])
        self.store.add_score(
            task_id,
            "auto",
            g["passed"],
            g["severity"],
            note=f"wrong fields: {g['wrong_fields']}" if g["wrong_fields"] else None,
            recommendation=rec,
            fields=self.store.cipher.seal(fields),
        )

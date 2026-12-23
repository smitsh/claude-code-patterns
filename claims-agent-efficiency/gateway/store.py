"""Trace store, config registry and replay queue. Runs on Postgres; SQLite works for tests and demos."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    Text,
)

from gateway.blobs import BlobStore
from gateway.config import Config

RECOMMENDATIONS = ("approve", "request_information", "escalate")

md = MetaData()
TS = DateTime(timezone=True)

claim = Table(
    "claim",
    md,
    Column("claim_id", String, primary_key=True),
    Column("claim_set", String, nullable=False, index=True),  # tuning | holdout[-n] | shadow
    Column("data_ref", String, nullable=False),  # input, recorded calls, snapshot, verified answer
    Column("expires_at", TS, nullable=False),
)
config = Table(
    "config",
    md,
    Column("version", String, primary_key=True),
    Column("content_hash", String, nullable=False),
    Column("body", JSON, nullable=False),
    Column("prompt_hashes", JSON, nullable=False),  # prompts the config was proven on; set on approval
)
registry = Table(
    "registry",
    md,
    Column("id", Integer, primary_key=True),
    Column("active", String, nullable=False),
    Column("previous", String),
    Column("shadow", String),
    Column("passthrough", Boolean, nullable=False),
)
activation = Table(
    "activation",
    md,
    Column("id", Integer, primary_key=True),
    Column("at", TS, nullable=False),
    Column("action", String, nullable=False),
    Column("version", String),
    Column("replay_id", String),
    Column("forced", Boolean, nullable=False),
)
task = Table(
    "task",
    md,
    Column("task_id", String, primary_key=True),
    Column("claim_id", String, nullable=False, index=True),
    Column("config_version", String, nullable=False),
    Column("replay_id", String, index=True),  # null for live traffic
    Column("arm", String),
    Column("salt", String),
    Column("state", JSON, nullable=False),  # escalated sub-tasks, compacted tool calls
    Column("recommendation", String),
    Column("fields", Text),  # encrypted
    Column("success", Boolean),
    Column("invalid_reason", String),
    Column("total_cost", Float, nullable=False, default=0.0),
    Column("created_at", TS, nullable=False),
    Column("expires_at", TS, nullable=False),
)
step = Table(
    "step",
    md,
    Column("step_id", String, primary_key=True),
    Column("task_id", ForeignKey("task.task_id"), nullable=False, index=True),
    Column("order", Integer, nullable=False),
    Column("step_type", String, nullable=False),
    Column("model", String, nullable=False),
    Column("mode", String, nullable=False),
    Column("status", Integer, nullable=False),
    Column("input_tokens", Integer),
    Column("cached_tokens", Integer),
    Column("output_tokens", Integer),
    Column("cost", Float),  # null when the provider sent no usage
    Column("latency_ms", Integer, nullable=False),
    Column("escalated", String),  # why this answer was discarded for a frontier one
    Column("prompt_hash", String),
    Column("payload_ref", String),
)
tool_call = Table(
    "tool_call",
    md,
    Column("id", Integer, primary_key=True),
    Column("task_id", ForeignKey("task.task_id"), nullable=False, index=True),
    Column("step_id", String, nullable=False),
    Column("call_id", String, nullable=False),
    Column("tool", String, nullable=False),
    Column("arguments", Text, nullable=False),  # encrypted
    Column("result_ref", String),
    Column("kind", String, nullable=False),  # read | write
    sa.UniqueConstraint("task_id", "call_id"),
)
score = Table(
    "score",
    md,
    Column("id", Integer, primary_key=True),
    Column("task_id", ForeignKey("task.task_id"), nullable=False, index=True),
    Column("grader", String, nullable=False),  # auto | adjuster:<name>
    Column("passed", Boolean, nullable=False),
    Column("severity", String),  # wrong_approval | missed_escalation
    Column("note", Text),  # encrypted
)
replay = Table(
    "replay",
    md,
    Column("replay_id", String, primary_key=True),
    Column("claim_set", String, nullable=False),
    Column("baseline", String, nullable=False),
    Column("candidate", String, nullable=False),
    Column("prior_holdout_runs", Integer, nullable=False),
    Column("created_at", TS, nullable=False),
)
replay_item = Table(
    "replay_item",
    md,  # also the job queue
    Column("id", Integer, primary_key=True),
    Column("replay_id", ForeignKey("replay.replay_id"), nullable=False, index=True),
    Column("claim_id", String, nullable=False),
    Column("baseline_task", String),
    Column("candidate_task", String),
    Column("status", String, nullable=False, index=True),  # queued | running | done | failed
    Column("attempts", Integer, nullable=False),
    Column("lease_until", Float, nullable=False),
    sa.UniqueConstraint("replay_id", "claim_id"),
)


def now() -> datetime:
    return datetime.now(UTC)


def is_holdout(claim_set: str) -> bool:
    """'holdout', 'holdout-2', ...: each set of unseen claims can decide one comparison."""
    return claim_set == "holdout" or claim_set.startswith("holdout-")


class Conflict(Exception):
    """The request is well-formed but not allowed in the current state."""


class Store:
    def __init__(self, url: str, blobs: BlobStore, retention_days: int = 90):
        kwargs: dict[str, Any] = {"pool_size": 20, "max_overflow": 20, "pool_pre_ping": True}
        if url.startswith("sqlite"):
            kwargs = {"connect_args": {"timeout": 60}}
        self.engine = sa.create_engine(url, **kwargs)
        if url.startswith("sqlite"):
            sa.event.listen(self.engine, "connect", _sqlite_pragmas)
        self.blobs = blobs
        self.cipher = blobs.cipher
        self.retention = timedelta(days=retention_days)

    def create_schema(self) -> None:
        with self.engine.begin() as c:
            if c.dialect.name == "postgresql":  # gateway and workers may start together
                c.execute(sa.text("SELECT pg_advisory_xact_lock(727001)"))
            md.create_all(c)

    # -- small helpers ---------------------------------------------------------------------

    def rows(self, query) -> list[dict[str, Any]]:
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(query).mappings()]

    def one(self, query) -> dict[str, Any] | None:
        found = self.rows(query)
        return found[0] if found else None

    # -- configs ---------------------------------------------------------------------------

    def sync_configs(self, configs: dict[str, Config], default: str) -> None:
        with self.engine.begin() as c:
            if c.dialect.name == "postgresql":
                c.execute(sa.text("SELECT pg_advisory_xact_lock(727002)"))
            known = {r.version: r.content_hash for r in c.execute(sa.select(config))}
            for cfg in configs.values():
                if cfg.version not in known:
                    c.execute(
                        config.insert().values(
                            version=cfg.version,
                            content_hash=cfg.content_hash,
                            body=cfg.model_dump(),
                            prompt_hashes=[],
                        )
                    )
                elif known[cfg.version] != cfg.content_hash:
                    raise RuntimeError(f"config {cfg.version} changed after release; add a new version instead")
            if not c.execute(sa.select(registry.c.id)).first():
                c.execute(registry.insert().values(id=1, active=default, passthrough=False))

    def registry(self) -> dict[str, Any]:
        return self.one(sa.select(registry)) or {}

    def approved_prompts(self, version: str) -> list[str]:
        row = self.one(sa.select(config.c.prompt_hashes).where(config.c.version == version))
        return row["prompt_hashes"] if row else []

    def set_registry(
        self,
        action: str,
        version: str | None = None,
        replay_id: str | None = None,
        forced: bool = False,
        prompt_hashes: list[str] | None = None,
        **values: Any,
    ) -> None:
        with self.engine.begin() as c:
            c.execute(registry.update().values(**values))
            if prompt_hashes is not None:
                c.execute(config.update().where(config.c.version == version).values(prompt_hashes=prompt_hashes))
            c.execute(
                activation.insert().values(at=now(), action=action, version=version, replay_id=replay_id, forced=forced)
            )

    # -- tasks and steps -------------------------------------------------------------------

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return self.one(sa.select(task).where(task.c.task_id == task_id))

    def create_task(
        self,
        task_id: str,
        claim_id: str,
        version: str,
        replay_id: str | None = None,
        arm: str | None = None,
        salt: str | None = None,
    ) -> dict[str, Any]:
        row = dict(
            task_id=task_id,
            claim_id=claim_id,
            config_version=version,
            replay_id=replay_id,
            arm=arm,
            salt=salt,
            state={},
            total_cost=0.0,
            created_at=now(),
            expires_at=now() + self.retention,
        )
        try:
            with self.engine.begin() as c:
                c.execute(task.insert().values(**row))
        except sa.exc.IntegrityError:  # two first calls raced
            pass
        return self.get_task(task_id)

    def update_task(self, task_id: str, **values: Any) -> None:
        with self.engine.begin() as c:
            c.execute(task.update().where(task.c.task_id == task_id).values(**values))

    def progress(self, task_id: str) -> tuple[int, dict[str, int]]:
        """(answers the agent has used so far, tokens each model has cached for this claim)."""
        q = (
            sa.select(step.c.model, step.c.input_tokens, step.c.output_tokens, step.c.escalated)
            .where(step.c.task_id == task_id, step.c.status == 200)
            .order_by(step.c.order)
        )
        rows = self.rows(q)
        warm = {r["model"]: r["input_tokens"] or 0 for r in rows}
        return sum(r["escalated"] is None for r in rows), warm

    def add_step(self, task_id: str, payload: dict[str, Any], calls: list[dict[str, Any]], **values: Any) -> None:
        messages = [self.blobs.put(task_id, m) for m in payload.pop("messages")]
        ref = self.blobs.put(task_id, {**payload, "messages": messages})
        step_id = uuid.uuid4().hex
        with self.engine.begin() as c:
            order = c.execute(sa.select(sa.func.count()).where(step.c.task_id == task_id)).scalar_one()
            c.execute(step.insert().values(step_id=step_id, task_id=task_id, order=order, payload_ref=ref, **values))
            if values.get("cost"):
                c.execute(
                    task.update().where(task.c.task_id == task_id).values(total_cost=task.c.total_cost + values["cost"])
                )
            seen = set(c.execute(sa.select(tool_call.c.call_id).where(tool_call.c.task_id == task_id)).scalars())
            for call in calls:
                if call["call_id"] in seen:  # some providers reuse ids; the first use wins
                    continue
                seen.add(call["call_id"])
                c.execute(tool_call.insert().values(task_id=task_id, step_id=step_id, **call))

    def record_tool_results(self, task_id: str, results: dict[str, str]) -> None:
        """Attach results, seen in the agent's next request, to the calls that asked for them."""
        if not results:
            return
        open_calls = self.rows(
            sa.select(tool_call.c.id, tool_call.c.call_id).where(
                tool_call.c.task_id == task_id, tool_call.c.result_ref.is_(None)
            )
        )
        for r in open_calls:
            if r["call_id"] in results:
                ref = self.blobs.put(task_id, results[r["call_id"]])
                with self.engine.begin() as c:
                    c.execute(tool_call.update().where(tool_call.c.id == r["id"]).values(result_ref=ref))

    def tool_calls(self, task_id: str) -> list[dict[str, Any]]:
        rows = self.rows(sa.select(tool_call).where(tool_call.c.task_id == task_id).order_by(tool_call.c.id))
        for r in rows:
            r["arguments"] = self.cipher.open(r["arguments"])
        return rows

    def add_score(
        self,
        task_id: str,
        grader: str,
        passed: bool,
        severity: str | None,
        note: str | None = None,
        **task_values: Any,
    ) -> None:
        with self.engine.begin() as c:
            c.execute(score.delete().where(score.c.task_id == task_id, score.c.grader == grader))
            c.execute(
                score.insert().values(
                    task_id=task_id,
                    grader=grader,
                    passed=passed,
                    severity=severity,
                    note=None if note is None else self.cipher.seal(note),
                )
            )
            c.execute(task.update().where(task.c.task_id == task_id).values(success=passed, **task_values))

    # -- claims ----------------------------------------------------------------------------

    def add_claim(self, claim_set: str, record: dict[str, Any]) -> None:
        ref = self.blobs.put("claim:" + record["claim_id"], record)
        with self.engine.begin() as c:
            c.execute(
                claim.insert().values(
                    claim_id=record["claim_id"],
                    claim_set=claim_set,
                    data_ref=ref,
                    expires_at=now() + self.retention,
                )
            )

    def get_claim(self, claim_id: str) -> dict[str, Any] | None:
        row = self.one(sa.select(claim).where(claim.c.claim_id == claim_id))
        return row and self.blobs.get("claim:" + claim_id, row["data_ref"])

    # -- replays ---------------------------------------------------------------------------

    def create_replay(
        self, claim_set: str, baseline: str, candidate: str, force: bool = False, replay_id: str | None = None
    ) -> str:
        replay_id = replay_id or uuid.uuid4().hex[:12]
        with self.engine.begin() as c:
            if c.dialect.name == "postgresql":
                c.execute(sa.text("SELECT pg_advisory_xact_lock(727003)"))
            ids = (
                c.execute(sa.select(claim.c.claim_id).where(claim.c.claim_set == claim_set).order_by(claim.c.claim_id))
                .scalars()
                .all()
            )
            if not ids:
                raise Conflict(f"no claims in set {claim_set!r}")
            prior = 0
            if is_holdout(claim_set):
                prior = c.execute(
                    sa.select(sa.func.count()).select_from(replay).where(replay.c.claim_set == claim_set)
                ).scalar_one()
            if prior and not force:
                raise Conflict(f"{claim_set} has already been used; a second look is no longer unseen data")
            c.execute(
                replay.insert().values(
                    replay_id=replay_id,
                    claim_set=claim_set,
                    baseline=baseline,
                    candidate=candidate,
                    prior_holdout_runs=prior,
                    created_at=now(),
                )
            )
            c.execute(
                replay_item.insert(),
                [dict(replay_id=replay_id, claim_id=i, status="queued", attempts=0, lease_until=0.0) for i in ids],
            )
        return replay_id

    def add_shadow_item(self, version: str, claim_id: str, live_task: dict[str, Any]) -> None:
        """Shadow runs are replays whose baseline arm is the live task."""
        base = live_task["config_version"]
        # One shadow replay per pair of configs, so a config change never mixes two baselines.
        replay_id = "shadow-" + hashlib.sha256(json.dumps([base, version]).encode()).hexdigest()[:12]
        try:
            with self.engine.begin() as c:
                c.execute(
                    replay.insert().values(
                        replay_id=replay_id,
                        claim_set="shadow",
                        baseline=base,
                        candidate=version,
                        prior_holdout_runs=0,
                        created_at=now(),
                    )
                )
        except sa.exc.IntegrityError:
            pass
        with self.engine.begin() as c:
            c.execute(
                replay_item.insert().values(
                    replay_id=replay_id,
                    claim_id=claim_id,
                    baseline_task=live_task["task_id"],
                    status="queued",
                    attempts=0,
                    lease_until=0.0,
                )
            )

    def get_replay(self, replay_id: str) -> dict[str, Any] | None:
        return self.one(sa.select(replay).where(replay.c.replay_id == replay_id))

    def replay_items(self, replay_id: str) -> list[dict[str, Any]]:
        return self.rows(
            sa.select(replay_item).where(replay_item.c.replay_id == replay_id).order_by(replay_item.c.claim_id)
        )

    def replay_tasks(self, replay_id: str) -> dict[str, dict[str, Any]]:
        """Tasks behind a replay's final attempts, by id, with their scores."""
        items = sa.select(replay_item).where(replay_item.c.replay_id == replay_id).subquery()
        wanted = sa.select(items.c.baseline_task).union(sa.select(items.c.candidate_task))
        out = {
            r["task_id"]: {**r, "fields": self.cipher.open(r["fields"]), "scores": []}
            for r in self.rows(sa.select(task).where(task.c.task_id.in_(wanted)))
        }
        for s in self.rows(sa.select(score).where(score.c.task_id.in_(wanted)).order_by(score.c.id)):
            out[s["task_id"]]["scores"].append(s)
        return out

    def replay_steps(self, replay_id: str) -> list[dict[str, Any]]:
        items = sa.select(replay_item).where(replay_item.c.replay_id == replay_id).subquery()
        wanted = sa.select(items.c.baseline_task).union(sa.select(items.c.candidate_task))
        return self.rows(sa.select(step).where(step.c.task_id.in_(wanted)))

    def claim_job(self, lease_s: float = 900) -> dict[str, Any] | None:
        """Take one queued (or abandoned) item. The guarded UPDATE makes this safe with many workers."""
        ready = sa.or_(
            replay_item.c.status == "queued",
            sa.and_(replay_item.c.status == "running", replay_item.c.lease_until < time.time()),
        )
        pick = sa.select(replay_item).where(ready).order_by(replay_item.c.id).limit(1)
        while True:
            with self.engine.begin() as c:
                row = c.execute(pick.with_for_update(skip_locked=True)).mappings().first()
                if row is None:
                    return None
                got = c.execute(
                    replay_item.update()
                    .where(
                        replay_item.c.id == row["id"],
                        replay_item.c.attempts == row["attempts"],
                        ready,
                    )
                    .values(status="running", attempts=row["attempts"] + 1, lease_until=time.time() + lease_s)
                )
                if got.rowcount == 1:
                    return {**row, "attempts": row["attempts"] + 1}

    def finish_job(self, item_id: int, attempt: int, status: str, **values: Any) -> None:
        """Ignored if the lease expired and another worker has taken the item over."""
        with self.engine.begin() as c:
            c.execute(
                replay_item.update()
                .where(replay_item.c.id == item_id, replay_item.c.attempts == attempt)
                .values(status=status, **values)
            )

    # -- retention -------------------------------------------------------------------------

    def purge_expired(self, at: datetime | None = None) -> dict[str, int]:
        at = at or now()
        tasks = [r["task_id"] for r in self.rows(sa.select(task.c.task_id).where(task.c.expires_at <= at))]
        claims = [r["claim_id"] for r in self.rows(sa.select(claim.c.claim_id).where(claim.c.expires_at <= at))]
        for t in tasks:
            self.blobs.purge(t)
            with self.engine.begin() as c:
                for table in (tool_call, score, step, task):
                    c.execute(table.delete().where(table.c.task_id == t))
        for i in claims:
            self.blobs.purge("claim:" + i)
            with self.engine.begin() as c:
                c.execute(claim.delete().where(claim.c.claim_id == i))
        return {"tasks": len(tasks), "claims": len(claims)}


def _sqlite_pragmas(conn, _record) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=OFF")

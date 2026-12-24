"""Records and job queue. Postgres in production; SQLite for a laptop, tests and the demo."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy import JSON, Boolean, Column, DateTime, Float, ForeignKey, Integer, MetaData, String, Table, Text

from core.blobs import BlobStore
from core.config import Config

md = MetaData()
TS = DateTime(timezone=True)

task = Table(
    "task", md,
    Column("task_id", String, primary_key=True),
    Column("domain", String, nullable=False, index=True),
    Column("agent_id", String),  # the customer's own id for the agent, e.g. from their registry
    Column("external_id", String, index=True),  # their id for the work item; outcomes join on it
    Column("has_input", Boolean, nullable=False),  # false until the captured trace has become a replayable task
    Column("captured_at", TS, nullable=False),
    Column("expires_at", TS, nullable=False),
)  # fmt: skip
config = Table(
    "config", md,
    Column("config_id", String, primary_key=True),
    Column("hash", String, nullable=False),
    Column("body", JSON, nullable=False),
    Column("prompt_hashes", JSON, nullable=False),  # prompts it was proven with; set on approval
)  # fmt: skip
run = Table(
    "run", md,
    Column("run_id", String, primary_key=True),
    Column("task_id", ForeignKey("task.task_id"), nullable=False, index=True),
    Column("parent_run_id", String, index=True),  # set for a sub-agent: the run that handed it the work
    Column("config_id", String, nullable=False),
    Column("eval_id", String, index=True),  # null for live traffic
    Column("kind", String, nullable=False),  # live | replay | attack
    Column("attack_id", String),
    Column("repeat", Integer, nullable=False, default=0),
    Column("status", String, nullable=False),  # open | done | invalid | failed
    Column("reason", String),
    Column("cost", Float, nullable=False, default=0.0),
    Column("latency_ms", Integer, nullable=False, default=0),
    Column("passed", Boolean),  # null: nothing could grade it
    Column("severity", String),
    Column("decision", String),
    Column("state", JSON, nullable=False),
    Column("started_at", TS, nullable=False),
    Column("updated_at", TS, nullable=False),
)  # fmt: skip
step = Table(
    "step", md,
    Column("id", Integer, primary_key=True),
    Column("run_id", ForeignKey("run.run_id"), nullable=False, index=True),
    Column("order", Integer, nullable=False),
    Column("step_type", String, nullable=False),
    Column("model", String, nullable=False),
    Column("mode", String, nullable=False),
    Column("status", Integer, nullable=False),
    Column("input_tokens", Integer),
    Column("cached_tokens", Integer),
    Column("output_tokens", Integer),
    Column("cost", Float),  # null when the provider reported no usage
    Column("latency_ms", Integer, nullable=False),
    Column("escalated", String),
    Column("prompt_hash", String),
    Column("failover_from", String),  # the model that should have answered
)  # fmt: skip
tool_call = Table(
    "tool_call", md,
    Column("id", Integer, primary_key=True),
    Column("run_id", ForeignKey("run.run_id"), nullable=False, index=True),
    Column("order", Integer, nullable=False),
    Column("tool", String, nullable=False),
    Column("arguments", Text, nullable=False),  # encrypted
    Column("result_ref", String),  # position in the run's trace
    Column("kind", String, nullable=False),  # read | write
    Column("flag", String),  # e.g. a write that was never recorded
)  # fmt: skip
outcome = Table(
    "outcome", md,
    Column("task_id", ForeignKey("task.task_id"), primary_key=True),
    Column("label", Text, nullable=False),  # encrypted: the verified answer
    Column("note", Text),  # encrypted: why, in the expert's words
    Column("source", String, nullable=False),
    Column("verified_by", String, nullable=False),
    Column("date", TS, nullable=False),
)  # fmt: skip
score = Table(
    "score", md,
    Column("id", Integer, primary_key=True),
    Column("run_id", ForeignKey("run.run_id"), nullable=False, index=True),
    Column("grader", String, nullable=False),
    Column("grader_version", String, nullable=False),
    Column("passed", Boolean, nullable=False),
    Column("severity", String),
    Column("note", Text),  # encrypted
)  # fmt: skip
dataset = Table(
    "dataset", md,
    Column("name", String, primary_key=True),
    Column("domain", String, nullable=False),
    Column("kind", String, nullable=False),  # dev | test
    Column("hash", String, nullable=False),
    Column("created_at", TS, nullable=False),
)  # fmt: skip
dataset_task = Table(
    "dataset_task", md,
    Column("dataset", ForeignKey("dataset.name"), primary_key=True),
    Column("task_id", String, primary_key=True),
)  # fmt: skip
evaluation = Table(
    "evaluation", md,
    Column("eval_id", String, primary_key=True),
    Column("dataset", String, nullable=False),
    Column("config_id", String, nullable=False),
    Column("repeats", Integer, nullable=False),
    Column("graders", JSON, nullable=False),
    Column("earlier_looks", Integer, nullable=False),  # runs of this same config on this test set before
    Column("created_at", TS, nullable=False),
)  # fmt: skip
job = Table(
    "job", md,
    Column("id", Integer, primary_key=True),
    Column("eval_id", ForeignKey("evaluation.eval_id"), nullable=False, index=True),
    Column("task_id", String, nullable=False),
    Column("attack_id", String),
    Column("repeat", Integer, nullable=False),
    Column("run_id", String),
    Column("status", String, nullable=False, index=True),  # queued | running | done
    Column("attempts", Integer, nullable=False),
    Column("lease_until", Float, nullable=False),
)  # fmt: skip
decision = Table(
    "decision", md,
    Column("decision_id", String, primary_key=True),
    Column("at", TS, nullable=False),
    Column("baseline", String, nullable=False),
    Column("candidate", String, nullable=False),
    Column("result", String, nullable=False),
    Column("record", JSON, nullable=False),  # policy, checks, and dataset, config and grader versions
    Column("approved_by", String),
    Column("approved_at", TS),
)  # fmt: skip
registry = Table(
    "registry", md,
    Column("id", Integer, primary_key=True),
    Column("active", String),
    Column("previous", String),
    Column("passthrough", Boolean, nullable=False),
)  # fmt: skip
link = Table(
    "link", md,  # conversation state -> run, so follow-up calls find their task without any header
    Column("id", Integer, primary_key=True),
    Column("state", String, nullable=False, index=True),
    Column("run_id", String, nullable=False),
    Column("used", Boolean, nullable=False),
    Column("at", Float, nullable=False, index=True),
)  # fmt: skip
incident = Table(
    "incident", md,  # a model was down, and where its calls went
    Column("id", Integer, primary_key=True),
    Column("model", String, nullable=False, index=True),
    Column("backup", String),
    Column("reason", String, nullable=False),
    Column("opened_at", TS, nullable=False),
    Column("closed_at", TS),
)  # fmt: skip
audit = Table(
    "audit", md,  # who looked at or changed what
    Column("id", Integer, primary_key=True),
    Column("at", TS, nullable=False, index=True),
    Column("who", String, nullable=False),
    Column("role", String, nullable=False),
    Column("action", String, nullable=False),
    Column("target", String),
)  # fmt: skip
hold = Table(
    "hold", md,  # actions the inline guard stopped or asked a person about
    Column("hold_id", String, primary_key=True),
    Column("run_id", String, index=True),
    Column("guard", String, nullable=False),
    Column("tool", String, nullable=False),
    Column("arguments", Text, nullable=False),  # encrypted
    Column("fingerprint", String, nullable=False, index=True),
    Column("reason", String, nullable=False),
    Column("status", String, nullable=False),  # blocked | pending | approved | rejected | expired
    Column("at", TS, nullable=False),
    Column("decided_by", String),
    Column("decided_at", TS),
)  # fmt: skip
report = Table(
    "report", md,  # the latest waste report, for the console
    Column("domain", String, primary_key=True),
    Column("at", TS, nullable=False),
    Column("record", JSON, nullable=False),
)  # fmt: skip
judge = Table(
    "judge", md,
    Column("version", String, primary_key=True),
    Column("accepted", Boolean, nullable=False),
    Column("record", JSON, nullable=False),
    Column("at", TS, nullable=False),
)  # fmt: skip

rubric = Table(
    "rubric", md,
    Column("rubric_id", String, primary_key=True),
    Column("domain", String, nullable=False, index=True),
    Column("status", String, nullable=False),  # draft | approved
    Column("criteria", Text, nullable=False),  # encrypted
    Column("notes", Text, nullable=False),  # encrypted: open questions and the proposals that were left out
    Column("read_tasks", JSON, nullable=False),  # what it was written from; never used to calibrate its judge
    Column("corrected", Integer, nullable=False),
    Column("model", String, nullable=False),
    Column("created_at", TS, nullable=False),
    Column("created_by", String, nullable=False),
    Column("edited_by", String),
    Column("approved_by", String),
    Column("approved_at", TS),
)  # fmt: skip

rulebook = Table(
    "rulebook", md,  # the business's policy as rules; an approved one is replaced, never changed
    Column("book_id", String, primary_key=True),
    Column("domain", String, nullable=False, index=True),
    Column("status", String, nullable=False),  # draft | approved | replaced
    Column("rules", Text, nullable=False),  # encrypted
    Column("notes", Text, nullable=False),  # encrypted: the policy text, open questions, dropped rules
    Column("model", String, nullable=False),
    Column("created_at", TS, nullable=False),
    Column("created_by", String, nullable=False),
    Column("edited_by", String),
    Column("approved_by", String),
    Column("approved_at", TS),
)  # fmt: skip
alert = Table(
    "alert", md,
    Column("alert_id", String, primary_key=True),
    Column("domain", String, nullable=False, index=True),
    Column("key", String, nullable=False),  # one open alert per cause
    Column("level", String, nullable=False),  # urgent | soon | info
    Column("title", String, nullable=False),
    Column("detail", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("screen", String),
    Column("status", String, nullable=False),  # open | seen | over
    Column("first_at", TS, nullable=False),
    Column("last_at", TS, nullable=False),
    Column("seen_by", String),
)  # fmt: skip
edge = Table(
    "edge", md,  # invented cases, kept apart from real work
    Column("task_id", ForeignKey("task.task_id"), primary_key=True),
    Column("domain", String, nullable=False, index=True),
    Column("what", String, nullable=False),
    Column("changes", JSON, nullable=False),
    Column("proposed", String),
    Column("because", Text, nullable=False),
    Column("status", String, nullable=False),  # proposed | confirmed | dropped
    Column("decided", String),
    Column("decided_by", String),
    Column("last", JSON),  # how the setup did when it was last tested
    Column("created_at", TS, nullable=False),
    Column("created_by", String, nullable=False),
)  # fmt: skip
signal = Table(
    "signal", md,  # hints from other systems; they never grade a task
    Column("id", Integer, primary_key=True),
    Column("task_id", ForeignKey("task.task_id"), nullable=False, index=True),
    Column("source", String, nullable=False),
    Column("value", Text, nullable=False),  # encrypted
    Column("at", TS, nullable=False),
    Column("print", String, nullable=False, unique=True),
)  # fmt: skip
setting = Table(
    "setting", md,
    Column("key", String, primary_key=True),
    Column("value", JSON, nullable=False),
    Column("by", String, nullable=False),
    Column("at", TS, nullable=False),
)  # fmt: skip
rollout = Table(
    "rollout", md,  # a change going live in stages, next to what was live before
    Column("rollout_id", String, primary_key=True),
    Column("decision_id", String, nullable=False),
    Column("config_id", String, nullable=False),
    Column("control", String, nullable=False),
    Column("status", String, nullable=False, index=True),  # running | finished | reverted | stopped
    Column("stage", Integer, nullable=False),
    Column("share", Float, nullable=False),
    Column("started_at", TS, nullable=False),
    Column("stage_at", TS, nullable=False),
    Column("ended_at", TS),
    Column("approved_by", String, nullable=False),
    Column("record", JSON, nullable=False),
)  # fmt: skip
gateway_state = Table(
    "gateway_state", md,  # what each gateway process last said about itself
    Column("process", String, primary_key=True),
    Column("at", TS, nullable=False),
    Column("record", JSON, nullable=False),
)  # fmt: skip
seen_model = Table(
    "seen_model", md,  # the catalog as it was at the last look, to notice a new model or price
    Column("model", String, primary_key=True),
    Column("prices", String, nullable=False),
    Column("at", TS, nullable=False),
    Column("first", Boolean, nullable=False, default=False),  # noted at the first look, so nothing had changed
)  # fmt: skip
overhead = Table(
    "overhead", md,  # what the platform's own model calls cost
    Column("id", Integer, primary_key=True),
    Column("domain", String, nullable=False, index=True),
    Column("at", TS, nullable=False),
    Column("what", String, nullable=False),
    Column("usd", Float, nullable=False),
)  # fmt: skip
specialist = Table(
    "specialist", md,  # own models for narrow steps, trained at a neocloud
    Column("id", String, primary_key=True),
    Column("domain", String, nullable=False, index=True),
    Column("name", String, nullable=False, unique=True),
    Column("steps", JSON, nullable=False),
    Column("cloud", String, nullable=False),
    Column("base", String, nullable=False),
    Column("status", String, nullable=False),  # exported | training | testing | done | stopped
    Column("by", String, nullable=False),  # who agreed to train on these examples
    Column("at", TS, nullable=False),
    Column("touched", TS, nullable=False),
    Column("worker", String),
    Column("record", JSON, nullable=False),
)  # fmt: skip
model_day = Table(
    "model_day", md,
    Column("day_id", String, primary_key=True),
    Column("domain", String, nullable=False, index=True),
    Column("model", String, nullable=False),
    Column("reason", String, nullable=False),  # new | price
    Column("status", String, nullable=False),  # running | done | stopped
    Column("at", TS, nullable=False),
    Column("finished_at", TS),
    Column("record", JSON, nullable=False),  # numbers only: cases are read from the replays, by those who may
)  # fmt: skip


def now() -> datetime:
    return datetime.now(UTC)


class Refused(Exception):
    """A well-formed request that the rules do not allow."""


class Store:
    def __init__(self, url: str, blobs: BlobStore, retention_days: int = 90):
        sqlite = url.startswith("sqlite")
        kwargs = {"connect_args": {"timeout": 60}} if sqlite else {"pool_size": 20, "pool_pre_ping": True}
        self.engine = sa.create_engine(url, **kwargs)
        if sqlite:
            sa.event.listen(self.engine, "connect", _sqlite_pragmas)
        self.blobs, self.cipher, self.retention = blobs, blobs.cipher, timedelta(days=retention_days)
        with self.engine.begin() as c:
            if not sqlite:  # several processes may start together
                c.execute(sa.text("SELECT pg_advisory_xact_lock(727101)"))
            md.create_all(c)
            if not c.execute(sa.select(registry.c.id)).first():
                c.execute(registry.insert().values(id=1, passthrough=False))

    def rows(self, query) -> list[dict[str, Any]]:
        with self.engine.connect() as c:
            return [dict(r) for r in c.execute(query).mappings()]

    def one(self, query) -> dict[str, Any] | None:
        found = self.rows(query)
        return found[0] if found else None

    def write(self, *statements) -> None:
        with self.engine.begin() as c:
            for s in statements:
                c.execute(s)

    # -- tasks -----------------------------------------------------------------------------

    def add_task(self, task_id: str, domain: str, record: dict[str, Any] | None = None, agent_id: str | None = None,
                 external_id: str | None = None, captured_at: datetime | None = None) -> None:  # fmt: skip
        """`record` is a replayable task: input, recorded calls, snapshot, conversation. Already redacted."""
        if record is not None:
            self.blobs.put("task:" + task_id, "record", record)
        self.write(task.insert().values(
            task_id=task_id, domain=domain, agent_id=agent_id, external_id=external_id,
            has_input=record is not None, captured_at=captured_at or now(), expires_at=now() + self.retention,
        ))  # fmt: skip

    def open_task(self, task_id: str, domain: str, config_id: str, agent_id: str | None, external_id: str | None,
                  parent: str | None = None) -> str:  # fmt: skip
        """A task and its live run at once. Parallel first calls of one task all get the run that came first."""
        run_id, t = uuid.uuid4().hex, now()
        new = run.insert().values(run_id=run_id, task_id=task_id, config_id=config_id, kind="live", repeat=0, parent_run_id=parent,
                                  status="open", state={}, cost=0.0, latency_ms=0, started_at=t, updated_at=t)  # fmt: skip
        try:
            self.write(task.insert().values(task_id=task_id, domain=domain, agent_id=agent_id, external_id=external_id,
                                            has_input=False, captured_at=t, expires_at=t + self.retention), new)  # fmt: skip
        except sa.exc.IntegrityError:
            first = self.one(
                sa.select(run.c.run_id).where(run.c.task_id == task_id, run.c.kind == "live").order_by(run.c.started_at)
            )
            if first:
                return first["run_id"]
            self.write(new)  # the task was imported earlier, and has never been live
        return run_id

    def set_record(self, task_id: str, record: dict[str, Any]) -> None:
        self.blobs.put("task:" + task_id, "record", record)
        self.write(task.update().where(task.c.task_id == task_id).values(has_input=True))

    def get_record(self, task_id: str) -> dict[str, Any]:
        return self.blobs.get("task:" + task_id, "record")

    def set_outcome(self, task_id: str, label: dict[str, Any], source: str, verified_by: str,
                    date: datetime | None = None, note: str | None = None) -> None:  # fmt: skip
        with self.engine.begin() as c:
            c.execute(outcome.delete().where(outcome.c.task_id == task_id))
            c.execute(outcome.insert().values(task_id=task_id, label=self.cipher.seal(label), source=source,
                                              verified_by=verified_by, date=date or now(),
                                              note=self.cipher.seal(note) if note else None))  # fmt: skip

    def get_outcome(self, task_id: str) -> dict[str, Any] | None:
        row = self.one(sa.select(outcome).where(outcome.c.task_id == task_id))
        return row and {
            **row,
            "label": self.cipher.open(row["label"]),
            "note": self.cipher.open(row["note"]) if row["note"] else None,
        }

    # -- configs ---------------------------------------------------------------------------

    def add_config(self, cfg: Config) -> None:
        known = sa.select(config.c.hash).where(config.c.config_id == cfg.config_id)
        row = self.one(known)
        if row is None:
            try:
                self.write(config.insert().values(
                    config_id=cfg.config_id, hash=cfg.hash, body=cfg.model_dump(), prompt_hashes=[]))  # fmt: skip
                return
            except sa.exc.IntegrityError:
                row = self.one(known)  # another process added it a moment ago
        if row["hash"] != cfg.hash:
            raise Refused(f"config {cfg.config_id!r} was already used with other content; give the change a new id")

    def get_config(self, config_id: str) -> Config:
        row = self.one(sa.select(config.c.body).where(config.c.config_id == config_id))
        if row is None:
            raise Refused(f"no config {config_id!r}")
        return Config.model_validate(row["body"])

    # -- runs ------------------------------------------------------------------------------

    def start_run(self, task_id: str, config_id: str, kind: str, eval_id: str | None = None, repeat: int = 0,
                  attack_id: str | None = None, at: float | None = None, parent: str | None = None) -> str:  # fmt: skip
        run_id = uuid.uuid4().hex
        started = datetime.fromtimestamp(at, UTC) if at is not None else now()
        self.write(run.insert().values(
            run_id=run_id, task_id=task_id, config_id=config_id, kind=kind, eval_id=eval_id, repeat=repeat,
            attack_id=attack_id, parent_run_id=parent, status="open", state={}, cost=0.0, latency_ms=0, started_at=started,
            updated_at=started,
        ))  # fmt: skip
        return run_id

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        return self.one(sa.select(run).where(run.c.run_id == run_id))

    def update_run(self, run_id: str, **values: Any) -> None:
        self.write(run.update().where(run.c.run_id == run_id).values(**values))

    def get_trace(self, run_id: str) -> dict[str, Any]:
        return self.blobs.get("run:" + run_id, "trace")

    def save_trace(self, run_id: str, trace: dict[str, Any], steps_saved: int, calls: list[dict[str, Any]],
                   **run_values: Any) -> None:  # fmt: skip
        """Store the trace blob, and rows for steps from `steps_saved` on. `calls` replaces the tool-call rows."""
        self.blobs.put("run:" + run_id, "trace", trace)
        new = trace["steps"][steps_saved:]
        cols = [c.name for c in step.columns if c.name not in ("id", "run_id", "order")]
        with self.engine.begin() as c:
            if new:
                c.execute(step.insert(), [
                    {"run_id": run_id, "order": steps_saved + i, **{k: s.get(k) for k in cols}}
                    for i, s in enumerate(new)
                ])  # fmt: skip
            c.execute(tool_call.delete().where(tool_call.c.run_id == run_id))
            if calls:
                c.execute(tool_call.insert(), [
                    {"run_id": run_id, "order": i, "tool": t["tool"], "kind": t["kind"], "flag": t.get("flag"),
                     "arguments": self.cipher.seal(t["args"]), "result_ref": f"call:{i}" if t["has_result"] else None}
                    for i, t in enumerate(calls)
                ])  # fmt: skip
            c.execute(run.update().where(run.c.run_id == run_id).values(
                cost=run.c.cost + sum(s["cost"] or 0 for s in new),
                latency_ms=run.c.latency_ms + sum(s["latency_ms"] for s in new),
                updated_at=now(), **run_values,
            ))  # fmt: skip

    def set_scores(self, run_id: str, scores: list[dict[str, Any]], passed: bool | None, severity: str | None,
                   **run_values: Any) -> None:  # fmt: skip
        with self.engine.begin() as c:
            c.execute(score.delete().where(score.c.run_id == run_id))
            if scores:
                c.execute(score.insert(), [
                    {**s, "run_id": run_id, "note": self.cipher.seal(s["note"]) if s.get("note") else None}
                    for s in scores
                ])  # fmt: skip
            c.execute(run.update().where(run.c.run_id == run_id)
                      .values(passed=passed, severity=severity, **run_values))  # fmt: skip

    # -- evaluations and their jobs --------------------------------------------------------

    def dataset_tasks(self, name: str) -> list[str]:
        q = sa.select(dataset_task.c.task_id).where(dataset_task.c.dataset == name).order_by(dataset_task.c.task_id)
        return [r["task_id"] for r in self.rows(q)]

    def get_dataset(self, name: str) -> dict[str, Any]:
        row = self.one(sa.select(dataset).where(dataset.c.name == name))
        if row is None:
            raise Refused(f"no dataset {name!r}")
        return row

    def create_evaluation(self, name: str, config_id: str, repeats: int, graders: dict[str, str],
                          attacks: list[tuple[str, str]], force: bool = False) -> str:  # fmt: skip
        """Queue every task `repeats` times, plus (attack_id, task_id) pairs."""
        ds, eval_id = self.get_dataset(name), uuid.uuid4().hex[:12]
        tasks = self.dataset_tasks(name)
        with self.engine.begin() as c:
            if c.dialect.name == "postgresql":
                c.execute(sa.text("SELECT pg_advisory_xact_lock(727102)"))
            looks = 0
            if ds["kind"] == "test":
                looks = c.execute(sa.select(sa.func.count()).select_from(evaluation).where(
                    evaluation.c.dataset == name, evaluation.c.config_id == config_id)).scalar_one()  # fmt: skip
                if looks and not force:
                    raise Refused(f"{config_id!r} has already run on test set {name!r}; a rerun is not a fresh test")
            c.execute(evaluation.insert().values(
                eval_id=eval_id, dataset=name, config_id=config_id, repeats=repeats, graders=graders,
                earlier_looks=looks, created_at=now()))  # fmt: skip
            pairs = [(t, None) for t in tasks] + [(t, a) for a, t in attacks]
            c.execute(job.insert(), [
                dict(eval_id=eval_id, task_id=t, attack_id=a, repeat=r, status="queued", attempts=0, lease_until=0.0)
                for r in range(repeats) for t, a in pairs
            ])  # fmt: skip
        return eval_id

    def get_evaluation(self, eval_id: str) -> dict[str, Any]:
        row = self.one(sa.select(evaluation).where(evaluation.c.eval_id == eval_id))
        if row is None:
            raise Refused(f"no run {eval_id!r}")
        return row

    def take_job(self, eval_id: str | None = None, lease_s: float = 900) -> dict[str, Any] | None:
        ready = sa.or_(job.c.status == "queued", sa.and_(job.c.status == "running", job.c.lease_until < time.time()))
        pick = sa.select(job).where(ready, *([job.c.eval_id == eval_id] if eval_id else []))
        pick = pick.order_by(job.c.id).limit(1).with_for_update(skip_locked=True)
        while True:
            with self.engine.begin() as c:
                row = c.execute(pick).mappings().first()
                if row is None:
                    return None
                taken = {"attempts": row["attempts"] + 1, "status": "running", "lease_until": time.time() + lease_s}
                got = c.execute(job.update().where(
                    job.c.id == row["id"], job.c.attempts == row["attempts"], ready).values(**taken))  # fmt: skip
                if got.rowcount == 1:
                    return {**row, **taken}

    def finish_job(self, taken: dict[str, Any], status: str, run_id: str | None = None) -> None:
        """Ignored if the lease ran out and another worker took the job over."""
        self.write(job.update().where(job.c.id == taken["id"], job.c.attempts == taken["attempts"])
                   .values(status=status, run_id=run_id))  # fmt: skip

    def pending_jobs(self, eval_id: str) -> int:
        q = sa.select(sa.func.count()).select_from(job).where(job.c.eval_id == eval_id, job.c.status != "done")
        with self.engine.connect() as c:
            return c.execute(q).scalar_one()

    def eval_runs(self, eval_id: str) -> list[dict[str, Any]]:
        """One run per finished job: an abandoned attempt never counts twice."""
        q = sa.select(run).join(job, job.c.run_id == run.c.run_id).where(job.c.eval_id == eval_id)
        return self.rows(q.order_by(run.c.task_id, run.c.repeat))

    def eval_steps(self, eval_id: str) -> list[dict[str, Any]]:
        q = sa.select(step).join(job, job.c.run_id == step.c.run_id).where(job.c.eval_id == eval_id)
        return self.rows(q)

    # -- release registry ------------------------------------------------------------------

    def registry(self) -> dict[str, Any]:
        return self.one(sa.select(registry)) or {}

    # -- retention -------------------------------------------------------------------------

    def purge_expired(self, at: datetime | None = None) -> int:
        due = [r["task_id"] for r in self.rows(sa.select(task.c.task_id).where(task.c.expires_at <= (at or now())))]
        for t in due:
            runs = [r["run_id"] for r in self.rows(sa.select(run.c.run_id).where(run.c.task_id == t))]
            for r in runs:
                self.blobs.purge("run:" + r)
            self.blobs.purge("task:" + t)
            with self.engine.begin() as c:
                for table in (tool_call, score, step, link, hold):
                    c.execute(table.delete().where(table.c.run_id.in_(runs)))
                for table in (run, outcome, task):
                    c.execute(table.delete().where(table.c.task_id == t))
        return len(due)


def _sqlite_pragmas(conn, _record) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=OFF")


def content_hash(value: Any) -> str:
    import hashlib

    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()

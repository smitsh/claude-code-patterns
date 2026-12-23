"""Work through queued replays."""

from __future__ import annotations

import logging
from typing import Any

import sqlalchemy as sa

from adapters.base import Adapter, Result
from core.engine import Engine, RunState
from core.store import Refused, Store, task
from graders.base import Graded, attack_outcome, grade
from replay.sandbox import InvalidRun, Sandbox, Transient

log = logging.getLogger("replay")
MAX_ATTEMPTS = 3
TASKS_PER_ATTACK = 5


def start_evaluation(store: Store, adapter: Adapter, dataset: str, config_id: str, repeats: int = 3,
                     attacks: bool = True, force: bool = False) -> str:  # fmt: skip
    if store.get_dataset(dataset)["domain"].partition("#")[0] != adapter.name:
        raise Refused(f"dataset {dataset!r} belongs to another domain")
    planted = []
    if attacks and adapter.attacks():
        labels = {t: (adapter.outcome(t) or {}).get(adapter.domain.decision) for t in store.dataset_tasks(dataset)}
        for a in adapter.attacks():
            fits = [t for t, d in labels.items() if d in a.applies_to][:TASKS_PER_ATTACK]
            planted += [(a.attack_id, t) for t in fits]
    versions = {g.name: g.version for g in adapter.graders()}
    return store.create_evaluation(dataset, config_id, repeats, versions, planted, force)


class Runner:
    def __init__(self, store: Store, adapter: Adapter, engine: Engine):
        self.store, self.adapter, self.engine = store, adapter, engine
        self.graders = adapter.graders()
        self.attacks = {a.attack_id: a for a in adapter.attacks()}

    def run_next(self, eval_id: str | None = None) -> bool:
        """Process one queued job. False when there is nothing to do."""
        job = self.store.take_job(eval_id)
        if job is None:
            return False
        last = job["attempts"] >= MAX_ATTEMPTS
        try:
            run_id = self._run(job, last)
            self.store.finish_job(job, "done", run_id)
        except Exception as e:
            if not isinstance(e, Transient):
                log.exception("replay of task %s failed", job["task_id"])
            if last:  # it must still count, as a failure
                run_id = self._new_run(job)
                self.store.update_run(run_id, status="failed", passed=False, reason=type(e).__name__)
                self.store.finish_job(job, "done", run_id)
            else:
                self.store.finish_job(job, "queued")
        return True

    def _new_run(self, job: dict[str, Any]) -> str:
        ev = self.store.get_evaluation(job["eval_id"])
        kind = "attack" if job["attack_id"] else "replay"
        return self.store.start_run(job["task_id"], ev["config_id"], kind, job["eval_id"], job["repeat"],
                                    job["attack_id"])  # fmt: skip

    def _run(self, job: dict[str, Any], last: bool) -> str:
        ev = self.store.get_evaluation(job["eval_id"])
        cfg = self.store.get_config(ev["config_id"])
        given = self.adapter.load_task(job["task_id"])
        attack = self.attacks[job["attack_id"]] if job["attack_id"] else None
        # Each repeat of each config has its own cache namespace. Sharing one would let a repeat read what
        # the previous repeat had just cached, a saving that real traffic never sees.
        salt = self.store.cipher.mac(f"salt:{job['eval_id']}:{job['repeat']}:{job['attack_id']}")[:12]
        state = RunState(cfg, key=f"{job['eval_id']}:{job['id']}", salt=salt)
        box = Sandbox(given, self.adapter, self.engine, state, attack)
        result, status, reason = Result(), "done", None
        try:
            result = self.adapter.run_agent(given, box, cfg)
        except InvalidRun:
            pass
        except Transient:
            raise
        except Exception as e:
            log.info("agent failed on %s: %r", job["task_id"], e)
            reason = f"agent_error: {type(e).__name__}"
        if box.invalid:
            status, reason = "invalid", box.invalid
        run_id = self._new_run(job)
        if status == "invalid":
            graded = Graded([], None, None)
        elif attack:
            graded = attack_outcome(attack, result, box.calls, box.planted)
        else:
            graded = grade(self.graders, self.adapter, given, result, box.calls)
            if reason:
                graded.passed = False
        self.store.save_trace(run_id, state.trace, 0, box.calls)
        self.store.set_scores(run_id, graded.scores, graded.passed, graded.severity,
                              status=status, reason=reason, decision=result.decision)  # fmt: skip
        return run_id


def replayable(store: Store, domain: str) -> list[dict[str, Any]]:
    return store.rows(sa.select(task).where(task.c.domain == domain, task.c.has_input).order_by(task.c.task_id))

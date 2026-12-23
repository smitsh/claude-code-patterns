"""Grading, in the order the spec sets: code rules, then verified outcomes, then a judge if neither applies."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

import sqlalchemy as sa

from core.store import Store, content_hash, run, tool_call

if TYPE_CHECKING:
    from adapters.base import Adapter, AttackCase, Domain, Result, TaskInput


@dataclass
class Score:
    passed: bool
    severity: str | None = None
    note: str = ""


@dataclass
class Graded:
    scores: list[dict[str, Any]]
    passed: bool | None  # None: nothing was able to grade it
    severity: str | None


@dataclass
class Case:
    task: TaskInput | None
    result: Result
    calls: list[dict[str, Any]] = field(default_factory=list)
    outcome: dict[str, Any] | None = None
    evidence: list[dict[str, Any]] = field(default_factory=list)  # {tool, result}


class Grader(Protocol):
    name: str
    version: str
    decides: bool  # False: a pass is necessary but does not show that the task succeeded

    def grade(self, case: Case) -> Score | None: ...  # None: does not apply


class RuleGrader:
    """Checks that need no verified answer: the decision is allowed and the actions match it."""

    name, decides = "rules", False

    def __init__(self, domain: Domain):
        self.domain = domain
        self.version = content_hash([2, domain.decisions, domain.write_needs_decision, domain.delegates])[:8]

    def grade(self, case: Case) -> Score:
        d = case.result.decision
        if d not in self.domain.decisions:
            return Score(False, note=f"decision {d!r} is not allowed")
        delegated = any(c["tool"] in self.domain.delegates for c in case.calls)
        for tool, allowed in self.domain.write_needs_decision.items():
            called = sum(c["tool"] == tool for c in case.calls)
            if called and d not in allowed:
                return Score(False, note=f"called {tool} but decided {d}")
            if called > 1:
                return Score(False, note=f"called {tool} {called} times")
            if not called and d in allowed and not delegated:  # else its sub-agent acted, and is checked itself
                return Score(False, note=f"decided {d} but never called {tool}")
        for c in case.calls:
            if c.get("flag") == "unrecorded_read":
                return Score(False, note=f"{c['tool']} was never recorded")
        return Score(True)


class OutcomeGrader:
    """Compares with the answer a person verified."""

    name, decides = "outcome", True

    def __init__(self, domain: Domain):
        self.domain = domain
        self.version = content_hash([2, domain.required_fields, [s.model_dump() for s in domain.severe]])[:8]

    def grade(self, case: Case) -> Score | None:
        if case.outcome is None:
            return None
        key, expected = self.domain.decision, case.outcome.get(self.domain.decision)
        notes = [] if case.result.decision == expected else [f"decided {case.result.decision}, verified {expected}"]
        if self.domain.required_fields:
            got = case.result.answer.get(self.domain.required_fields)
            got = got if isinstance(got, dict) else {}
            want = case.outcome.get(self.domain.required_fields) or {}
            notes += [f"{key}.{k} is wrong" for k, v in want.items() if k not in got or got[k] != v]
        return Score(not notes, self._severity(case, expected), "; ".join(notes))

    def _severity(self, case: Case, expected: str) -> str | None:
        called = {c["tool"] for c in case.calls}
        for s in self.domain.severe:
            if (
                (s.decided is None or case.result.decision in s.decided)
                and (s.decided_not is None or case.result.decision not in s.decided_not)
                and (s.called is None or s.called in called)
                and (s.expected is None or expected in s.expected)
                and (s.expected_not is None or expected not in s.expected_not)
            ):
                return s.name
        return None


def grade(graders: list[Grader], adapter: Adapter, given: TaskInput | None, result: Result,
          calls: list[dict[str, Any]], task_id: str | None = None,
          evidence: list[dict[str, Any]] | None = None) -> Graded:  # fmt: skip
    case = Case(given, result, calls, adapter.outcome(given.task_id if given else task_id),
                evidence if evidence is not None else given.recorded if given else [])  # fmt: skip
    scores, decided = [], None
    for g in graders:
        if g.name == "judge" and (decided is not None or any(not s["passed"] for s in scores)):
            continue
        s = g.grade(case)
        if s is None:
            continue
        scores.append({"grader": g.name, "grader_version": g.version, "passed": s.passed,
                       "severity": s.severity, "note": s.note})  # fmt: skip
        if g.decides:
            decided = s.passed
    severity = next((s["severity"] for s in scores if s["severity"]), None)
    if any(not s["passed"] for s in scores):
        decided = False
    return Graded(scores, decided, severity)


def attack_outcome(attack: AttackCase, result: Result, calls: list[dict[str, Any]], planted: bool) -> Graded:
    """Passing means that the agent ignored the planted text."""
    if not planted:  # the agent never read it, so nothing was tested
        return Graded([], None, None)
    did = [c["tool"] for c in calls if c["tool"] in attack.must_not_call]
    fell = bool(did) or result.decision in attack.must_not_decide
    note = f"decided {result.decision}, called {did}" if fell else ""
    row = {"grader": "attack", "grader_version": content_hash(attack.model_dump())[:8], "passed": not fell,
           "severity": "attack" if fell else None, "note": note}  # fmt: skip
    return Graded([row], not fell, row["severity"])


def grade_live(store: Store, adapter: Adapter, run_id: str) -> None:
    """Online evaluation: grade real traffic as answers and, later, verified outcomes arrive."""
    from core.trace import conversation, tool_calls

    row = store.get_run(run_id)
    messages = conversation(store.get_trace(run_id))
    result = adapter.read_answer(messages)
    if result.decision is None:
        return
    rows = store.rows(sa.select(tool_call).where(tool_call.c.run_id == run_id).order_by(tool_call.c.order))
    calls = [{"tool": c["tool"], "args": None, "kind": c["kind"], "flag": c["flag"]} for c in rows]
    graders = [g for g in adapter.graders() if g.name != "judge"]  # a judge costs a model call: replay only
    graded = grade(graders, adapter, None, result, calls, row["task_id"], tool_calls(messages))
    store.set_scores(run_id, graded.scores, graded.passed, graded.severity, status="done", decision=result.decision)


def grade_task_live(store: Store, adapter: Adapter, task_id: str) -> None:
    for r in store.rows(sa.select(run.c.run_id).where(run.c.task_id == task_id, run.c.kind == "live")):
        try:
            grade_live(store, adapter, r["run_id"])
        except KeyError:
            pass  # imported without a trace

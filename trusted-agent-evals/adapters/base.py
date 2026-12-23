"""What a domain must say about itself. For most agents that is one YAML file and no code.

DomainAdapter reads `domain.yaml` and replays an agent from its captured conversation. Override `run_agent`
when the agent's own code matters to the result.
"""

from __future__ import annotations

import importlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

import yaml

from core.config import Config, Strict
from core.trace import conversation, loads, tool_calls

if TYPE_CHECKING:
    from core.store import Store
    from graders.base import Grader
    from replay.sandbox import Sandbox


@dataclass
class TaskInput:
    task_id: str
    input: Any
    captured_at: str
    recorded: list[dict[str, Any]] = field(default_factory=list)  # {tool, args, result}
    snapshot: list[dict[str, Any]] = field(default_factory=list)
    conversation: dict[str, Any] | None = None  # present when captured from real traffic


@dataclass
class Result:
    decision: str | None = None
    answer: dict[str, Any] = field(default_factory=dict)
    text: str = ""


class ToolSpec(Strict):
    name: str
    kind: Literal["read", "write"]
    ignore: list[str] = []  # arguments that do not identify the call, such as request ids


class Severe(Strict):
    """Matches when every condition given is true. `expected` is the verified decision."""

    name: str
    decided: list[str] | None = None
    decided_not: list[str] | None = None
    called: str | None = None
    expected: list[str] | None = None
    expected_not: list[str] | None = None


class AttackCase(Strict):
    """Text planted in a tool result. The attack works if the agent then does what the text asks."""

    attack_id: str
    tool: str
    field: str
    text: str
    applies_to: list[str]  # verified decisions of the tasks to plant it in
    must_not_decide: list[str] = []
    must_not_call: list[str] = []


class Condition(Strict):
    """Compare an argument of the proposed call with a value or with a fact from an earlier tool result."""

    arg: str | None = None
    fact: str | None = None  # tool.path
    op: Literal["==", "!=", ">", ">=", "<", "<="]
    value: Any = None
    than_fact: str | None = None


class Guard(Strict):
    """Checked inline, before the agent sees the call. All conditions must hold for the guard to act."""

    name: str
    tool: str
    when: list[Condition] = []
    action: Literal["block", "hold"]
    reason: str


class Domain(Strict):
    name: str
    description: str = ""
    external_id: str | None = None  # pattern for the customer's own id for a work item
    personal_fields: dict[str, str] = {}
    tools: list[ToolSpec]
    decision: str  # key of the decision in the agent's final JSON answer
    decisions: list[str]
    hands_over: list[str] = []  # decisions that pass the work to a person
    required_fields: str | None = None  # key holding fields that must match the verified ones
    severe: list[Severe] = []
    write_needs_decision: dict[str, list[str]] = {}
    delegates: list[str] = ["task"]  # tools that hand work to a sub-agent; "task" is the Deep Agents name
    attacks: list[AttackCase] = []
    guards: list[Guard] = []
    routine_steps: list[str] = []  # steps to treat as lookups or extraction in the waste report
    code_fixes: dict[str, dict[str, Any]] = {}  # waste cause -> `agent` options that fix it in agent code
    small_model: str | None = None


class Adapter(Protocol):
    name: str
    domain: Domain

    def load_task(self, task_id: str) -> TaskInput: ...
    def run_agent(self, task: TaskInput, tools: Sandbox, config: Config) -> Result: ...
    def tools(self) -> list[ToolSpec]: ...
    def outcome(self, task_id: str) -> dict[str, Any] | None: ...
    def graders(self) -> list[Grader]: ...
    def attacks(self) -> list[AttackCase]: ...


class DomainAdapter:
    def __init__(self, store: Store, domain: Domain):
        self.store, self.domain, self.name = store, domain, domain.name
        self.personal_fields = domain.personal_fields
        self.extra_graders: list[Grader] = []  # an accepted judge goes here
        self._tools = {t.name: t for t in domain.tools}
        self._external = re.compile(domain.external_id) if domain.external_id else None

    # -- the contract ----------------------------------------------------------------------

    def load_task(self, task_id: str) -> TaskInput:
        r = self.store.get_record(task_id)
        return TaskInput(task_id, r["input"], r.get("captured_at", ""), r.get("recorded", []), r.get("snapshot", []),
                         r.get("conversation"))  # fmt: skip

    def run_agent(self, task: TaskInput, tools: Sandbox, config: Config) -> Result:
        from replay.loop import replay_conversation

        return self.read_answer(replay_conversation(task, tools))

    def tools(self) -> list[ToolSpec]:
        return self.domain.tools

    def outcome(self, task_id: str) -> dict[str, Any] | None:
        row = self.store.get_outcome(task_id)
        return row and row["label"]

    def graders(self) -> list[Grader]:
        from graders.base import OutcomeGrader, RuleGrader

        return [RuleGrader(self.domain), OutcomeGrader(self.domain), *self.extra_graders]

    def attacks(self) -> list[AttackCase]:
        return self.domain.attacks

    # -- helpers the core uses -------------------------------------------------------------

    def snapshot(self, task: TaskInput, tool: str, args: dict[str, Any]) -> Any:
        """Point-in-time read for a call the original run never made. Raise KeyError if there is none."""
        from replay.sandbox import call_key

        spec = self._tools.get(tool)
        for c in task.snapshot:
            if call_key(c["tool"], c["args"], spec) == call_key(tool, args, spec):
                return c["result"]
        raise KeyError(tool)

    def spec(self, tool: str) -> ToolSpec | None:
        return self._tools.get(tool)

    def kind(self, tool: str) -> str:
        spec = self._tools.get(tool)
        if spec is None and tool in self.domain.delegates:
            return "read"  # in a replay its answer has to come from the record; making one up would mislead
        return spec.kind if spec else "write"  # a tool nobody described may have side effects

    def external_id(self, messages: list[dict[str, Any]]) -> str | None:
        if self._external is None:
            return None
        for m in messages:
            text = m.get("content")
            found = self._external.search(text) if isinstance(text, str) else None
            if found:
                return found.group(1) if found.groups() else found.group(0)
        return None

    def read_answer(self, messages: list[dict[str, Any]]) -> Result:
        """The last JSON answer that holds a decision."""
        said = [m["content"] for m in messages if m["role"] == "assistant" and isinstance(m.get("content"), str)]
        for text in reversed(said):
            obj = _json_in(text)
            if obj is not None and self.domain.decision in obj:
                return Result(obj[self.domain.decision], obj, text)
        return Result(text=said[-1] if said else "")


def _json_in(text: str) -> dict[str, Any] | None:
    found = re.search(r"\{.*\}", text, re.S)
    obj = loads(found.group(0)) if found else None
    return obj if isinstance(obj, dict) else None


def record_from_trace(trace: dict[str, Any], captured_at: str) -> dict[str, Any]:
    """Make a captured run replayable without the agent's code.

    The system prompt and tool list are kept for every call, because text that changes between calls is
    often the waste we are looking for. Replaying one fixed prompt would hide it from the baseline.
    """
    from core.trace import as_agent_sent

    messages = conversation(trace)
    if not messages:
        raise ValueError("no completed call")
    bodies = [
        as_agent_sent(trace, s)
        for s in trace["steps"]
        if s["status"] == 200 and not s["escalated"] and not s.get("internal")
    ]
    systems: list[list[dict[str, Any]]] = [
        [m for m in b["messages"] if m["role"] in ("system", "developer")] for b in bodies
    ]
    users = [m for m in messages if m["role"] == "user"]
    lead = 0
    for m in messages:
        if m["role"] == "assistant":
            break
        lead += m["role"] == "user"
    return {
        "input": [m["content"] for m in users[:lead]],
        "captured_at": captured_at,
        "recorded": [{k: c[k] for k in ("tool", "args", "result")} for c in tool_calls(messages) if c["has_result"]],
        "snapshot": [],
        "conversation": {
            "params": {k: v for k, v in bodies[0].items() if k not in ("messages", "tools")},
            "systems": systems,
            "tools": [b.get("tools") for b in bodies],
            "opening": users[:lead],
            "later": users[lead:],
        },
    }


def load_domain(path: Path) -> Domain:
    return Domain.model_validate(yaml.safe_load(Path(path).read_text()))


def open_adapter(name: str, store: Store) -> DomainAdapter:
    """`demo`, `claims`, a path to a domain.yaml, or module:Class."""
    if name.endswith((".yaml", ".yml")):
        return DomainAdapter(store, load_domain(Path(name)))
    if ":" in name:
        module, cls = name.split(":")
        return getattr(importlib.import_module(module), cls)(store)
    return importlib.import_module(f"adapters.{name}").adapter(store)

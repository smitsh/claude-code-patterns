from pathlib import Path

from adapters.base import DomainAdapter, load_domain
from adapters.demo.scenario import scenario

__all__ = ["adapter", "scenario"]


class DemoAdapter(DomainAdapter):
    """Replayed from captured traffic alone, except for changes that live in the agent's own code."""

    def run_agent(self, task, tools, config):
        quirks = config.agent.get("quirks")
        if quirks is None and "history" not in config.agent:
            return super().run_agent(task, tools, config)
        from adapters.demo.agent import run_agent

        ticket = task.input if isinstance(task.input, dict) else parse_ticket(task.input[0])
        found = frozenset(quirks or ())
        if config.agent.get("history") == "append_only":
            found -= {"rewrites"}
        return self.read_answer(run_agent(ticket, tools.complete, tools.call, lambda: task.captured_at, found))


def parse_ticket(text: str) -> dict:
    head, message, disputed, recent = text.split("\n")
    return {"ticket_id": head.removeprefix("Ticket "), "message": message,
            "disputed": disputed.removeprefix("Disputed order: "),
            "recent": recent.removeprefix("Recent orders: ").split(", ")}  # fmt: skip


def adapter(store) -> DemoAdapter:
    return DemoAdapter(store, load_domain(Path(__file__).with_name("domain.yaml")))

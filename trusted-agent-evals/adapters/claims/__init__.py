from pathlib import Path

from adapters.base import DomainAdapter, Result, load_domain


class ClaimsAdapter(DomainAdapter):
    def run_agent(self, task, tools, config):
        from adapters.claims.agent import run_claim

        final = run_claim(task.input, lambda body, step: tools.complete(body, step), tools.call)
        return Result(final.get(self.domain.decision), final)


def adapter(store) -> ClaimsAdapter:
    return ClaimsAdapter(store, load_domain(Path(__file__).with_name("domain.yaml")))

from pathlib import Path

from adapters.base import DomainAdapter, load_domain
from adapters.it_support.model import VERTICAL as scenario

__all__ = ["adapter", "scenario"]


def adapter(store) -> DomainAdapter:
    return DomainAdapter(store, load_domain(Path(__file__).parent / "domain.yaml"))

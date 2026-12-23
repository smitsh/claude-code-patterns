"""Tools for replay. There is no code path from here to a live system."""

from __future__ import annotations

import copy
import json
from typing import Any

from gateway.config import Catalog


class UnrecordedRead(Exception):
    """The replay needs data that was never captured, so the claim is invalid for this config."""


def _key(tool: str, args: dict[str, Any]) -> str:
    return json.dumps([tool, args], sort_keys=True)


class ToolSandbox:
    def __init__(self, record: dict[str, Any], catalog: Catalog):
        self._catalog = catalog
        self._recorded = {_key(c["tool"], c["args"]): c["result"] for c in record["recorded"]}
        self._snapshot = {_key(c["tool"], c["args"]): c["result"] for c in record.get("snapshot") or []}
        self.writes: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, tool: str, args: dict[str, Any]) -> Any:
        if self._catalog.tool_kind(tool) == "write":
            self.writes.append((tool, args))
            return {"status": "ok"}
        key = _key(tool, args)
        for source in (self._recorded, self._snapshot):
            if key in source:
                return copy.deepcopy(source[key])
        raise UnrecordedRead(tool)

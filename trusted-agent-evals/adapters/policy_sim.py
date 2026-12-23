"""The simulated reader of a written policy. It understands only the sentences that its domain knows."""

from __future__ import annotations

import json
import re
from typing import Any

Known = dict[str, tuple[str, list[str], bool]]  # sentence -> (condition, right decisions, severe)


def read_policy(messages: list[dict[str, Any]], known: Known) -> dict[str, Any]:
    policy = json.loads(messages[-1]["content"])["policy"]
    rules, questions = [], []
    for line in filter(None, (x.strip(" -*\t") for x in policy.splitlines())):
        condition, expect, severe = known.get(line, ("", [], False))
        when = []
        for part in filter(None, condition.split(" and ")):
            fact, op, value = re.fullmatch(r"(\S+) (\S+) (.+)", part).groups()
            when.append({"fact": fact, "op": op, "than_fact": value[1:]} if value[0] == "@" else
                        {"fact": fact, "op": op, "value": json.loads(value)})  # fmt: skip
        rules.append({"quote": line, "text": line, "severe": severe, "expect": expect, "when": when})
        if not when:
            questions.append(f"Who decides when this applies? {line}"[:200])
    return {"role": "assistant", "content": json.dumps({"rules": rules, "questions": questions})}

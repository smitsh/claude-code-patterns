"""Replay an agent we have no code for, from its captured conversation.

Covers agents that are a model calling tools in a loop, with or without scripted user turns. Logic in the
agent's own code, such as choosing which prompt to send next, is not reproduced: give those a run_agent.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from core.trace import loads

if TYPE_CHECKING:
    from adapters.base import TaskInput
    from replay.sandbox import Sandbox

MAX_CALLS = 60


def replay_conversation(task: TaskInput, tools: Sandbox) -> list[dict[str, Any]]:
    c = task.conversation
    if c is None:
        raise ValueError(f"task {task.task_id} has no captured conversation; its adapter needs a run_agent")
    history, later = list(c["opening"]), list(c["later"])
    for n in range(MAX_CALLS):
        at = min(n, len(c["systems"]) - 1)  # the prompt as it was at this point of the original run
        body = {**c["params"], "messages": [*c["systems"][at], *history]}
        if c["tools"][at]:
            body["tools"] = c["tools"][at]
        message = tools.complete(body)["choices"][0]["message"]
        history.append({k: v for k, v in message.items() if v is not None})
        if message.get("tool_calls"):
            for call in message["tool_calls"]:
                result = tools.call(call["function"]["name"], loads(call["function"]["arguments"]))
                text = result if isinstance(result, str) else json.dumps(result)
                history.append({"role": "tool", "tool_call_id": call["id"], "content": text})
        elif later:
            history.append(later.pop(0))
        else:
            break
    return history

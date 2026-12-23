"""Queue an evaluation and work through it, on several processes if asked."""

from __future__ import annotations

import os
import subprocess
import sys

from core.config import Config
from core.platform import Platform
from replay.runner import Runner, start_evaluation


def evaluate(p: Platform, dataset: str, cfg: Config, repeats: int, processes: int = 1, force: bool = False) -> str:
    p.store.add_config(cfg)
    eval_id = start_evaluation(p.store, p.adapter, dataset, cfg.config_id, repeats, force=force)
    work(p, eval_id, processes)
    return eval_id


def work(p: Platform, eval_id: str | None, processes: int = 1) -> None:
    helpers = []
    if processes > 1:
        cmd = [sys.executable, "-m", "gate.cli", "worker", "--once", *(["--run", eval_id] if eval_id else [])]
        env = {**os.environ, **p.settings.env()}
        helpers = [subprocess.Popen(cmd, env=env) for _ in range(processes - 1)]
    runner = Runner(p.store, p.adapter, p.replay_engine())
    while runner.run_next(eval_id):
        pass
    for h in helpers:
        h.wait()
    while runner.run_next(eval_id):  # anything a helper gave back
        pass

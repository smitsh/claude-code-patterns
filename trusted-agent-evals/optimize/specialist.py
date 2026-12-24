"""Own models for narrow steps: find them, export verified examples, train at a neocloud, prove, and move over.

A step that is asked for all day and always answered in the same few ways does not need a large model. This finds such
steps, writes the examples that a small open model can learn them from, has it trained, and then treats the result like
any other change: replays on past work that was kept out of the training, the release gate, a named approver, a gradual
rollout, and the model that did the step before as its backup.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
import sqlalchemy as sa
import yaml
from pydantic import Field, model_validator

from core.config import Model, Prices, RoutingRules, Strict, step_matches
from core.platform import Platform
from core.store import (
    Refused,
    content_hash,
    dataset,
    dataset_task,
    now,
    outcome,
    run,
    seen_model,
    specialist,
    step,
    task,
)
from core.trace import unpack
from optimize import capacity, worth

log = logging.getLogger("specialist")
LOOK_BACK_DAYS, SAMPLED, MIN_EXAMPLES, MAX_TASKS, STUCK_H = 14, 60, 50, 5000, 6


class BaseModel(Strict):
    train_usd_per_million: float = Field(ge=0)
    prices: Prices | None = None
    usd_per_hour: float | None = Field(default=None, gt=0)
    gpu_tokens_per_s: float | None = Field(default=None, gt=0)  # input and output together, as measured by the cloud

    @model_validator(mode="after")
    def _priced(self) -> BaseModel:
        if self.prices is None and self.usd_per_hour is None:
            raise ValueError("give prices, usd_per_hour, or both")
        return self


class Cloud(Strict):
    base_url: str
    api_key_env: str | None = None
    api: Literal["openai", "manual"] = "openai"
    approved_for_customer_data: bool = False
    base_models: dict[str, BaseModel]


def clouds(p: Platform) -> dict[str, Cloud]:
    found = yaml.safe_load(Path(p.settings.neoclouds).read_text()) or {}
    return {k: Cloud.model_validate(v) for k, v in (found.get("clouds") or {}).items()}


# -- which steps are worth it ----------------------------------------------------------------


def _today(p: Platform):
    """Live runs under the setup that is live now, since that is what a new model has to beat."""
    active = p.store.registry()["active"] or "as-is"
    since = now() - timedelta(days=LOOK_BACK_DAYS)
    return (run.c.kind == "live", run.c.config_id == active, run.c.started_at > since), since


def steps(p: Platform) -> list[dict[str, Any]]:
    """Each kind of step: how often, what it costs now, how alike its answers are, and what is there to learn from."""
    where, since = _today(p)
    ours = sa.select(task.c.task_id).where(task.c.domain == p.adapter.name)
    q = (sa.select(step.c.step_type, step.c.model, sa.func.count().label("calls"), sa.func.sum(step.c.cost).label("cost"),
                   sa.func.sum(step.c.input_tokens).label("input"), sa.func.sum(step.c.output_tokens).label("output"),
                   sa.func.avg(step.c.latency_ms).label("latency"), sa.func.min(run.c.started_at).label("first"))
         .join(run, run.c.run_id == step.c.run_id)
         .where(*where, run.c.task_id.in_(ours), step.c.status == 200, step.c.cost.is_not(None))
         .group_by(step.c.step_type, step.c.model))  # fmt: skip
    rows = p.store.rows(q)
    if not rows:
        return []
    first = min(r["first"] for r in rows)
    first = first if first.tzinfo else first.replace(tzinfo=since.tzinfo)
    days = max(1.0, (now() - first).total_seconds() / 86400)
    by: dict[str, dict[str, Any]] = {}
    for r in rows:
        x = by.setdefault(r["step_type"], defaultdict(float) | {"models": Counter()})
        x["models"][r["model"]] += r["calls"]
        for k in ("calls", "cost", "input", "output"):
            x[k] += r[k] or 0
        x["latency"] += float(r["latency"] or 0) * r["calls"]
    total = sum(x["cost"] for x in by.values())
    cases = p.store.one(
        sa.select(sa.func.count(sa.distinct(run.c.task_id)).label("n")).where(*where, run.c.task_id.in_(ours))
    )["n"]
    alike, ready = _alike(p, where), _ready(p)
    out = []
    for name, x in by.items():
        n = x["calls"]
        out.append({"step": name, "model": x["models"].most_common(1)[0][0], "calls_per_day": n / days, "per_case": n / cases, "cost_per_call": x["cost"] / n,
                    "cost_per_month": x["cost"] / days * 30, "share": x["cost"] / total if total else 0, "input": x["input"] / n,
                    "output": x["output"] / n, "latency_ms": x["latency"] / n, "examples": ready.get(name, 0),
                    **alike.get(name, {"alike": None, "usual": None})})  # fmt: skip
    return sorted(out, key=lambda s: -s["cost_per_month"])


def _answer(message: dict[str, Any]) -> str:
    calls = message.get("tool_calls") or []
    return "calls " + " and ".join(sorted(c["function"]["name"] for c in calls)) if calls else "answers in words"


def _alike(p: Platform, where) -> dict[str, dict[str, Any]]:
    seen: dict[str, Counter[str]] = defaultdict(Counter)
    ids = p.store.rows(sa.select(run.c.run_id).join(task, task.c.task_id == run.c.task_id)
                       .where(*where, task.c.domain == p.adapter.name).order_by(run.c.started_at.desc()).limit(SAMPLED))  # fmt: skip
    for r in ids:
        for s in _good_steps(p, r["run_id"])[1]:
            seen[s["step_type"]][_answer(s["response"]["choices"][0]["message"])] += 1
    out = {}
    for name, c in seen.items():
        usual, n = c.most_common(1)[0]
        out[name] = {"alike": n / c.total(), "usual": usual}
    return out


def _good_steps(p: Platform, run_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    try:
        trace = p.store.get_trace(run_id)
    except KeyError:
        return {}, []
    return trace, [s for s in trace["steps"] if s["status"] == 200 and not s["escalated"] and not s.get("internal")]


def _kept_apart(p: Platform) -> set[str]:
    """Tasks that will judge the new model. A model must not learn from its own exam."""
    q = sa.select(dataset_task.c.task_id).join(dataset, dataset.c.name == dataset_task.c.dataset)
    return {r["task_id"] for r in p.store.rows(q.where(dataset.c.kind.in_(("dev", "test"))))}


def _teachers(p: Platform) -> list[dict[str, Any]]:
    """Live runs that a verified outcome proved right."""
    q = (sa.select(run.c.run_id, run.c.task_id).join(task, task.c.task_id == run.c.task_id)
         .join(outcome, outcome.c.task_id == run.c.task_id)
         .where(run.c.kind == "live", run.c.passed.is_(True), task.c.domain == p.adapter.name)
         .order_by(run.c.started_at.desc()))  # fmt: skip
    kept = _kept_apart(p)
    return [r for r in p.store.rows(q) if r["task_id"] not in kept][:MAX_TASKS]


def _ready(p: Platform) -> dict[str, int]:
    ids = [r["run_id"] for r in _teachers(p)]
    out: Counter[str] = Counter()
    for i in range(0, len(ids), 500):
        q = sa.select(step.c.step_type, sa.func.count().label("n")).where(
            step.c.run_id.in_(ids[i : i + 500]), step.c.status == 200
        )
        out.update({r["step_type"]: r["n"] for r in p.store.rows(q.group_by(step.c.step_type))})
    return out


def offers(p: Platform, chosen: list[str]) -> list[dict[str, Any]]:
    """What the chosen steps would cost at each cloud, with a dedicated GPU's break-even."""
    found = [s for s in steps(p) if s["step"] in chosen]
    if not found:
        raise Refused("choose at least one step that live tasks go through")
    a_day = sum(s["calls_per_day"] for s in found)
    paid = sum(s["cost_per_month"] for s in found)
    tokens = (sum(s["calls_per_day"] * s["input"] for s in found), sum(s["calls_per_day"] * s["output"] for s in found))
    pace, volume = _pace(found), worth.monthly_cases(p)
    calls, each = volume * sum(s["per_case"] for s in found), sum(tokens) / a_day
    shape = capacity.profile(p, chosen)
    out = []
    for name, c in clouds(p).items():
        for base, m in c.base_models.items():
            per_token = m.prices.cost(tokens[0], 0, tokens[1]) * 30 if m.prices else None
            gpu = m.usd_per_hour * capacity.HOURS if m.usd_per_hour else None
            gpus = (
                m.usd_per_hour
                and m.gpu_tokens_per_s
                and capacity.plan(
                    shape, calls, each, m.gpu_tokens_per_s, m.usd_per_hour, per_token / 30 / a_day if m.prices else None
                )
            )
            other = per_token if per_token is not None else paid  # what a dedicated GPU has to beat
            out.append({"cloud": name, "base": base, "approved": c.approved_for_customer_data, "api": c.api, "now": paid,
                        "calls_per_day": a_day, "cases_per_month": pace, "gpus": gpus or None, "per_token": per_token, "dedicated": gpu,
                        "break_even_calls_per_day": gpu * a_day / other if gpu and other else None})  # fmt: skip
    return out


def _pace(found: list[dict[str, Any]]) -> float:
    """Cases a month, going by the live work that these figures come from."""
    return max((s["calls_per_day"] / s["per_case"] for s in found if s["per_case"]), default=0.0) * 30


def _prices(m: BaseModel, tokens_per_day: float) -> Prices:
    if m.prices:
        return m.prices
    each = m.usd_per_hour * 24 / max(1.0, tokens_per_day) * 1e6
    return Prices(input=each, cached=each, output=each)


# -- examples --------------------------------------------------------------------------------


def examples(p: Platform, chosen: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """Chat examples in the usual fine-tuning format, from tasks with a verified good outcome, and the tasks used.

    They come from stored traces, so personal data in them is already replaced by placeholders.
    """
    out, used, not_allowed = [], [], Counter()
    for r in _teachers(p):
        trace, found = _good_steps(p, r["run_id"])
        before = len(out)
        for s in found:
            if not any(step_matches(c, s["step_type"]) for c in chosen):
                continue
            teacher = p.catalog.models.get(s["model"])
            if teacher is None or not teacher.outputs_may_train:
                not_allowed[s["model"]] += 1
                continue
            sent = unpack(trace, s["sent"])
            message = {
                k: v
                for k, v in s["response"]["choices"][0]["message"].items()
                if k in ("role", "content", "tool_calls")
            }
            row = {"messages": [*sent["messages"], message]} | ({"tools": sent["tools"]} if sent.get("tools") else {})
            out.append({"task": r["task_id"], "row": row})
        if len(out) > before:
            used.append(r["task_id"])
    if not out and not_allowed:
        names = ", ".join(sorted(not_allowed))
        raise Refused(f"these examples were written by {names}. Check that its terms let you train on its answers, then set "
                      "outputs_may_train in the catalog")  # fmt: skip
    if len(out) < MIN_EXAMPLES:
        raise Refused(f"{len(out)} verified examples are free for these steps, and it takes at least {MIN_EXAMPLES}. "
                      "Tasks in the development and test sets don't count")  # fmt: skip
    return out, used


def as_files(p: Platform, rows: list[dict[str, Any]]) -> tuple[bytes, bytes]:
    """(training, validation). A task is in one of them only; a tenth of them, and at least one, is for validation."""
    tasks = sorted({x["task"] for x in rows}, key=lambda t: p.store.cipher.mac("fold:" + t))
    held = set(tasks[: max(1, len(tasks) // 10)]) if len(tasks) > 1 else set()
    parts: tuple[list[str], list[str]] = ([], [])
    for x in rows:
        parts[x["task"] in held].append(json.dumps(x["row"], ensure_ascii=False))
    return tuple(("\n".join(part) + "\n").encode() if part else b"" for part in parts)  # type: ignore[return-value]


# -- training --------------------------------------------------------------------------------


class Trainer:
    """Fine-tuning through the OpenAI-style API that several clouds offer."""

    def __init__(self, cloud: Cloud, http: httpx.Client | None = None):
        self.url = os.path.expandvars(cloud.base_url).rstrip("/")
        key = os.environ.get(cloud.api_key_env or "", "")
        self.headers = {"authorization": f"Bearer {key}"} if key else {}
        self.http = http or httpx.Client(timeout=120)

    def _ask(self, method: str, path: str, **kw: Any) -> dict[str, Any]:
        try:
            r = self.http.request(method, f"{self.url}/{path}", headers=self.headers, **kw)
        except httpx.HTTPError as e:
            raise Refused(f"the cloud could not be reached ({type(e).__name__})") from e
        if r.status_code >= 300:
            raise Refused(f"the cloud answered {r.status_code} to {method} {path.split('/')[0]}")
        try:
            return r.json()
        except ValueError as e:
            raise Refused("the cloud sent no JSON") from e

    def start(self, train: bytes, check: bytes, base: str, suffix: str) -> dict[str, Any]:
        files = [self._ask("POST", "files", data={"purpose": "fine-tune"}, 
                           files={"file": (f"{n}.jsonl", data, "application/jsonl")})["id"]
                 for n, data in (("training", train), ("validation", check)) if data]  # fmt: skip
        job = {"model": base, "training_file": files[0], "suffix": suffix}
        if len(files) > 1:
            job["validation_file"] = files[1]
        return {"job": self._ask("POST", "fine_tuning/jobs", json=job)["id"], "files": files}

    def look(self, job: str) -> tuple[str, str | None]:
        r = self._ask("GET", f"fine_tuning/jobs/{job}")
        return r["status"], r.get("fine_tuned_model")

    def forget(self, files: list[str]) -> list[str]:
        """Delete the uploaded examples. Returns the ones that are still there."""
        left = []
        for f in files:
            try:
                self._ask("DELETE", f"files/{f}")
            except Refused:
                left.append(f)
        return left


def create(p: Platform, name: str, chosen: list[str], cloud: str, base: str, by: str, agreed: bool,
           anyway: bool = False) -> str:  # fmt: skip
    """Export the examples and start the training. With api: manual it stops at the file."""
    if not agreed:
        raise Refused("say that your company agrees to train a model on these examples at this cloud")
    if (
        not name.replace("-", "").isalnum()
        or name in p.catalog.models
        or p.store.one(sa.select(specialist).where(specialist.c.name == name))
    ):
        raise Refused("choose a new name, made of letters, digits and dashes")
    c = clouds(p).get(cloud)
    if c is None or base not in c.base_models:
        raise Refused(f"{cloud} with {base} is not in the list of neoclouds")
    if not c.approved_for_customer_data:
        raise Refused(f"{cloud} has not been cleared for customer data")
    rows, used = examples(p, chosen)
    train, check = as_files(p, rows)
    size = (len(train) + len(check)) // 4
    offer = next(o for o in offers(p, chosen) if (o["cloud"], o["base"]) == (cloud, base))
    training = size / 1e6 * c.base_models[base].train_usd_per_million
    proof = _proof_cost(p)
    if not anyway:
        after = offer["per_token"] if offer["per_token"] is not None else offer["dedicated"]
        scale = worth.monthly_cases(p) / max(
            1.0, offer["cases_per_month"]
        )  # the company may expect more than last week's pace
        after = after * scale if offer["per_token"] is not None else after
        worth.check(p, training + proof, offer["now"] * scale - after, "Training and proving it")
    record = {"examples": len(rows), "tasks": len(used), "hash": content_hash([train.decode(), check.decode()])[:12],
              "tokens": size, "training_cost": training, "proof_cost": proof,
              "written_by": sorted({s["model"] for s in steps(p) if s["step"] in chosen}), "offer": offer}  # fmt: skip
    id_ = uuid.uuid4().hex[:10]
    status = "exported"
    if c.api == "openai":
        record |= Trainer(c).start(train, check, base, name)
        status = "training"
    p.store.write(specialist.insert().values(id=id_, domain=p.adapter.name, name=name, steps=chosen, cloud=cloud, base=base,
                                             status=status, by=by, at=now(), touched=now(), record=record))  # fmt: skip
    return id_


def _proof_cost(p: Platform) -> float:
    """About what the replays will cost: the live setup and the new one, three times over both sets of past tasks."""
    from optimize import modelday, whatif

    dev, test = whatif.default_dataset(p), modelday._test_set(p)
    traces = whatif.sample(p, dev)
    each = whatif.estimate(traces, modelday._live_config(p), p.catalog)["then"]["cost"]
    return each * 2 * 3 * sum(len(p.store.dataset_tasks(n)) for n in (dev, test))


def _row(p: Platform, id_: str) -> dict[str, Any]:
    row = p.store.one(sa.select(specialist).where(specialist.c.id == id_, specialist.c.domain == p.adapter.name))
    if row is None:
        raise Refused("there is no such model")
    return row


def _set(p: Platform, row: dict[str, Any], status: str, **record: Any) -> dict[str, Any]:
    row = {**row, "status": status, "record": {**row["record"], **record}}
    p.store.write(
        specialist.update()
        .where(specialist.c.id == row["id"])
        .values(status=status, record=row["record"], touched=now())
    )
    return row


def register(p: Platform, id_: str, served_as: str) -> dict[str, Any]:
    """Make the trained model known to the gateway, with the model that does these steps today as its backup."""

    from optimize import modelday

    row = _row(p, id_)
    if row["record"].get("entry"):
        raise Refused("this model has already been registered")
    c = clouds(p)[row["cloud"]]
    mine = [s for s in steps(p) if s["step"] in row["steps"]]
    tokens = sum(s["calls_per_day"] * (s["input"] + s["output"]) for s in mine)
    if volume := worth.monthly_cases(p):  # a GPU by the hour costs less per token the more there is to do
        tokens *= volume / max(1.0, _pace(mine))
    before = Counter({s["model"]: s["cost_per_month"] for s in mine}).most_common()
    if not before:
        raise Refused("no live task has gone through these steps lately, so there is no backup to give it")
    entry = Model(base_url=c.base_url, api_key_env=c.api_key_env, provider=row["cloud"], approved_for_customer_data=True,
                  size="small", prices=_prices(c.base_models[row["base"]], tokens), served_as=served_as,
                  backups=[before[0][0]], allow_unproven_backups=True)  # fmt: skip  # it is what does the step today
    if not p.store.one(sa.select(seen_model)):
        modelday.news(p)  # nobody has taken stock yet: do it first, or every model would look new
    p.store.write(
        seen_model.delete().where(seen_model.c.model == row["name"]),
        seen_model.insert().values(
            model=row["name"], prices=content_hash(entry.prices.model_dump()), at=now(), first=True
        ),
    )
    row = _set(p, row, "testing", entry=entry.model_dump(mode="json"))
    p.reload_catalog()
    return row


# -- proving ---------------------------------------------------------------------------------


def with_specialist(live, name: str, chosen: list[str]):
    """The live setup, with these steps moved to the new model and everything else left alone."""
    old = live.routing or RoutingRules(small_model=name, small_steps={})
    groups = {g: [s for s in found if s not in chosen] for g, found in old.small_steps.items()}
    rules = old.model_copy(update={"small_steps": {g: s for g, s in groups.items() if s} | {name: chosen},
                                   "models": {**old.models, name: name}})  # fmt: skip
    return live.model_copy(update={"config_id": f"{live.config_id}+{name}", "routing": rules,
                                   "description": f"{live.config_id}, with {name} for {', '.join(chosen)}."})  # fmt: skip


def prove(p: Platform, row: dict[str, Any], processes: int = 1) -> dict[str, Any]:
    from optimize import modelday

    live = modelday._live_config(p)
    option = {"where": "these steps", "steps": row["steps"], "config": with_specialist(live, row["name"], row["steps"])}
    stage: dict[str, Any] = {}

    def note(**record: Any) -> None:
        stage.update(_set(p, row, "testing", **record))

    result = modelday._judge(p, row["name"], processes, note, [option], asked=True)
    return _set(p, row, "done", **result, stage=None)


def advance(p: Platform, processes: int = 1) -> list[str]:
    """Move every model one step on: ask how its training is going, or test it. The worker calls this."""
    moved = []
    for row in p.store.rows(sa.select(specialist).where(specialist.c.domain == p.adapter.name,
                                                        specialist.c.status.in_(("training", "testing")))):  # fmt: skip
        try:
            if row["status"] == "training":
                trainer = Trainer(clouds(p)[row["cloud"]])
                status, name = trainer.look(row["record"]["job"])
                if status in ("failed", "cancelled"):
                    _set(
                        p,
                        row,
                        "stopped",
                        why="The cloud could not finish the training.",
                        files=trainer.forget(row["record"]["files"]),
                    )
                elif status == "succeeded" and name and _claim(p, row):
                    row = _set(p, row, "training", files=trainer.forget(row["record"]["files"]))
                    register(p, row["id"], name)
                    p.store.write(specialist.update().where(specialist.c.id == row["id"]).values(worker=None))
                else:
                    continue
            elif _claim(p, row):
                p.reload_catalog()
                prove(p, row, processes)
            else:
                continue
        except Refused as e:
            if row["status"] == "training":
                log.warning("%s: %s; asking again later", row["name"], e)
                continue
            _set(p, row, "stopped", why=str(e))
        except Exception as e:
            log.exception("testing %s failed", row["name"])
            _set(p, row, "stopped", why=f"It failed with an internal error ({type(e).__name__}). Nothing was changed.")
        moved.append(row["name"])
    return moved


def _claim(p: Platform, row: dict[str, Any]) -> bool:
    """One worker tests a model. A claim that has not moved for hours belongs to a worker that is gone."""
    stale = sa.or_(specialist.c.worker.is_(None), specialist.c.touched < now() - timedelta(hours=STUCK_H))
    with p.store.engine.begin() as c:
        got = c.execute(
            specialist.update()
            .where(specialist.c.id == row["id"], specialist.c.status == row["status"], stale)
            .values(worker=uuid.uuid4().hex, touched=now())
        )
        return got.rowcount == 1


def listing(p: Platform) -> list[dict[str, Any]]:
    from core.store import decision

    out = []
    for r in p.store.rows(
        sa.select(specialist).where(specialist.c.domain == p.adapter.name).order_by(specialist.c.at.desc())
    ):
        x = r["record"]
        tried = (x.get("tried") or [{}])[0]
        d = (
            p.store.one(sa.select(decision).where(decision.c.decision_id == x["evidence"]))
            if x.get("evidence")
            else None
        )
        test = tried.get("test")
        saving = None
        if test and test.get("cut") is not None:
            saving = worth.monthly_cases(p) * (test["cost_before"] - test["cost"])
        out.append({"id": r["id"], "name": r["name"], "steps": r["steps"], "cloud": r["cloud"], "base": r["base"],
                    "status": r["status"],                    "by": r["by"], "at": r["at"], "examples": x["examples"], "tasks": x["tasks"],
                    "training_cost": x["training_cost"],
                    "written_by": x["written_by"], "hash": x["hash"], "still_uploaded": len(x.get("files") or []),
                    "why": x.get("why"),                    "stage": x.get("stage"), "verdict": x.get("verdict"), "dev": tried.get("dev"), "test": test,
                    "monthly_saving": saving,
                    "evidence": x.get("evidence"), "approved_by": d and d["approved_by"]})  # fmt: skip
    return out

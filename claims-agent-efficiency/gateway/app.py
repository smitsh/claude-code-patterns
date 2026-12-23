"""HTTP surface. Run with: uvicorn --factory gateway.app:from_env"""

import hmac
import json
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

import httpx
from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from data.redact import Redactor
from eval import review
from eval.graders import grade
from eval.report import build_report, to_markdown
from gateway.blobs import Cipher, FileBlobStore
from gateway.config import load_catalog, load_configs
from gateway.service import BadRequest, Forbidden, Gateway
from gateway.settings import Settings
from gateway.store import Conflict, Store

DEFAULT_CONFIG = "baseline"


class Outcome(BaseModel):
    decision: Literal["approve", "request_information", "escalate", "deny"]
    fields: dict[str, Any] = {}  # adjuster-verified values
    claim_input: dict[str, Any] | None = None  # what the agent was given; needed for shadow runs


class ReplayRequest(BaseModel):
    config_version: str
    claim_set: Annotated[str, Field(pattern=r"^(tuning|holdout(-\w+)?)$")]
    baseline_version: str = DEFAULT_CONFIG
    force: bool = False


class Activate(BaseModel):
    replay_id: str | None = None
    force: bool = False


class Shadow(BaseModel):
    version: str | None


class Passthrough(BaseModel):
    enabled: bool


class Review(BaseModel):
    claim_id: str
    reviewer: str
    accept_a: bool
    accept_b: bool
    note: str = ""


def build_store(settings: Settings) -> Store:
    store = Store(
        settings.database_url,
        FileBlobStore(Cipher(settings.trace_key), settings.blob_dir),
        settings.retention_days,
    )
    store.create_schema()
    return store


def from_env() -> FastAPI:
    settings = Settings.from_env()
    catalog = load_catalog(settings.config_dir)
    configs = load_configs(settings.config_dir, catalog)
    store = build_store(settings)
    store.sync_configs(configs, DEFAULT_CONFIG)
    http = httpx.Client(timeout=settings.upstream_timeout_s, limits=httpx.Limits(max_connections=100))
    return create_app(Gateway(store, catalog, configs, http), settings)


def create_app(gateway: Gateway, settings: Settings) -> FastAPI:
    store = gateway.store

    @asynccontextmanager
    async def lifespan(_app):
        yield
        gateway.http.close()

    app = FastAPI(title="Claims agent gateway", lifespan=lifespan)
    tokens = {
        "agent": settings.gateway_token,
        "admin": settings.admin_token,
        "reviewer": settings.review_token,
    }

    def role(authorization: Annotated[str, Header()] = "") -> str:
        given = authorization.removeprefix("Bearer ").encode()
        for name, token in tokens.items():
            if hmac.compare_digest(given, token.encode()):
                return name
        raise HTTPException(401, "bad token")

    def only(*allowed: str):
        def check(who: Annotated[str, Depends(role)]) -> str:
            if who not in allowed:
                raise HTTPException(403, f"not allowed for {who}")
            return who

        return Depends(check)

    @app.exception_handler(Conflict)
    def _conflict(_request, e):
        return JSONResponse({"detail": str(e)}, 409)

    def known(version: str) -> str:
        if version not in gateway.configs:
            raise HTTPException(404, f"no config {version!r}")
        return version

    # -- agent -----------------------------------------------------------------------------

    @app.post("/v1/chat/completions")
    def chat(
        body: Annotated[dict[str, Any], Body()],
        who: Annotated[str, only("agent", "admin")],
        x_task_id: Annotated[str | None, Header()] = None,
        x_step_type: Annotated[str, Header()] = "unknown",
        x_claim_id: Annotated[str | None, Header()] = None,
    ):
        try:
            r = gateway.complete(body, x_task_id, x_step_type, x_claim_id, internal=who == "admin")
        except BadRequest as e:
            raise HTTPException(400, str(e)) from e
        except Forbidden as e:
            raise HTTPException(403, str(e)) from e
        return JSONResponse(r.body, r.status, headers={"x-gateway-mode": r.mode})

    @app.get("/tasks/{task_id}/originals/{ref}", dependencies=[only("agent", "admin")])
    def original(task_id: str, ref: str):
        """The untrimmed tool output behind a `_trimmed` or `_compacted` marker."""
        try:
            value = store.blobs.get(task_id, ref)
        except KeyError:
            raise HTTPException(404, "not found") from None
        return PlainTextResponse(value if isinstance(value, str) else str(value))

    @app.post("/tasks/{task_id}/outcome", dependencies=[only("admin")])
    def outcome(task_id: str, o: Outcome):
        task = store.get_task(task_id)
        if task is None or task["replay_id"]:
            raise HTTPException(404, "no such live task")
        # The agent may never recommend a denial: escalating is its right answer to one.
        verified = {"recommendation": "escalate" if o.decision == "deny" else o.decision, "fields": o.fields}
        g = grade(task["recommendation"], store.cipher.open(task["fields"]), verified)
        store.add_score(task_id, "auto", g["passed"], g["severity"])
        return {
            "success": g["passed"],
            "severity": g["severity"],
            "total_cost": task["total_cost"],
            "shadow": _queue_shadow(task, o, verified),
        }

    def _queue_shadow(task, o: Outcome, verified) -> str:
        version = store.registry()["shadow"]
        if version is None:
            return "off"
        if version == task["config_version"]:
            return "skipped: already the live config"
        if o.claim_input is None:
            return "skipped: no claim_input"
        claim_id = f"shadow-{task['task_id']}-{version}"
        if store.get_claim(claim_id):
            return "queued"
        recorded = []
        for c in store.tool_calls(task["task_id"]):
            if c["kind"] == "read" and c["result_ref"]:
                recorded.append(
                    {
                        "tool": c["tool"],
                        "args": _json(c["arguments"]),
                        "result": _json(store.blobs.get(task["task_id"], c["result_ref"])),
                    }
                )
        clean = Redactor(store.cipher).record(
            {"input": o.claim_input, "recorded": recorded, "snapshot": [], "verified": verified}
        )
        store.add_claim("shadow", {"claim_id": claim_id, **clean})
        store.add_shadow_item(version, claim_id, task)
        return "queued"

    # -- replays and review ----------------------------------------------------------------

    @app.post("/replays", status_code=202, dependencies=[only("admin")])
    def start_replay(r: ReplayRequest):
        return {
            "replay_id": store.create_replay(r.claim_set, known(r.baseline_version), known(r.config_version), r.force)
        }

    @app.get("/replays/{replay_id}/report", dependencies=[only("admin")])
    def report(replay_id: str, format: Literal["json", "markdown"] = "json"):
        r = build_report(store, replay_id)
        if r is None:
            raise HTTPException(404, "no such replay")
        return PlainTextResponse(to_markdown(r)) if format == "markdown" else r

    @app.get("/replays/{replay_id}/reviews", dependencies=[only("reviewer")])
    def review_queue(replay_id: str):
        return review.queue(store, replay_id)

    @app.post("/replays/{replay_id}/reviews", status_code=204, dependencies=[only("reviewer")])
    def submit_review(replay_id: str, r: Review):
        try:
            review.submit(store, replay_id, r.claim_id, r.reviewer, r.accept_a, r.accept_b, r.note)
        except KeyError:
            raise HTTPException(404, "that claim is not up for review") from None

    # -- config registry -------------------------------------------------------------------

    @app.get("/configs", dependencies=[only("admin")])
    def configs():
        reg = store.registry()
        return {
            **{k: reg[k] for k in ("active", "previous", "shadow", "passthrough")},
            "versions": {v: c.description for v, c in gateway.configs.items()},
        }

    @app.post("/configs/{version}/activate", dependencies=[only("admin")])
    def activate(version: str, a: Activate):
        activate_config(gateway, known(version), a.replay_id, a.force)
        return configs()

    @app.post("/configs/rollback", dependencies=[only("admin")])
    def rollback():
        reg = store.registry()
        if not reg["previous"]:
            raise Conflict("nothing to roll back to")
        store.set_registry("rollback", reg["previous"], active=reg["previous"], previous=None)
        return configs()

    @app.put("/shadow", dependencies=[only("admin")])
    def shadow(s: Shadow):
        store.set_registry("shadow", s.version, shadow=s.version and known(s.version))
        return configs()

    @app.put("/passthrough", dependencies=[only("admin")])
    def passthrough(p: Passthrough):
        """The off switch. Applies to the next call, including claims already in progress."""
        store.set_registry("passthrough_on" if p.enabled else "passthrough_off", passthrough=p.enabled)
        return configs()

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "counters": dict(gateway.counters)}

    return app


def activate_config(gateway: Gateway, version: str, replay_id: str | None, force: bool = False) -> None:
    """Only a config that passed the gate on unseen claims may touch live traffic."""
    store = gateway.store
    hashes: list[str] = []
    if gateway.configs[version].mode == "optimize":
        report = build_report(store, replay_id) if replay_id else None
        proven = bool(report and report["gate"] == "pass" and report["candidate"] == version)
        if not proven and not force:
            raise Conflict(f"{version} needs a replay_id whose report passes the gate for it")
        if proven:
            hashes = sorted({s["prompt_hash"] for s in store.replay_steps(replay_id) if s["prompt_hash"]})
    active = store.registry()["active"]
    store.set_registry(
        "activate",
        version,
        replay_id,
        force,
        hashes,
        active=version,
        previous=active if active != version else store.registry()["previous"],
    )


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text

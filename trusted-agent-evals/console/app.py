"""The web console: what executives, reviewers and approvers see. Every sensitive view or change is logged."""

import base64
import hashlib
import hmac
import json
import secrets
import time
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlencode

import yaml
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from connectors import sync as connectors
from connectors.catalog import SPECS
from connectors.sync import Connection
from console import business, data, evidence, flow
from console.sso import SESSION_S as SSO_SESSION_S
from core.platform import Platform
from core.store import Refused, audit, now, registry
from gate import rollout
from gate.gate import rollback
from gateway.guard import decide_hold
from graders import rubric, rulebook
from graders.rubric import Criterion
from optimize import edges, modelday, moves, ops, specialist, worth
from optimize.whatif import Change

ROLES = {
    "executive": {"overview"},
    "reviewer": {"overview", "traces", "review"},
    "approver": {"overview", "traces", "review", "release"},
    "admin": {"overview", "traces", "review", "release", "audit"},
}
SESSION_S = 8 * 3600
STATIC = Path(__file__).parent / "static"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()  # tokens are long and random, so a plain hash is enough


def new_user(name: str, role: str) -> str:
    if role not in ROLES:
        raise ValueError(f"role must be one of {', '.join(ROLES)}")
    token = secrets.token_urlsafe(32)
    entry = yaml.safe_dump([{"name": name, "role": role, "token_sha256": _digest(token)}], sort_keys=False)
    return f"# Give {name} this token; it is not stored anywhere:\n# {token}\n# Add this to CONSOLE_USERS:\n{entry}"


def load_users(path: str) -> list[dict[str, str]]:
    if not path:
        raise SystemExit("CONSOLE_USERS must name the file of people who may sign in; see `agenteval user`")
    users = yaml.safe_load(Path(path).read_text()) or []
    for u in users:
        if u["role"] not in ROLES or len(u["token_sha256"]) != 64:
            raise SystemExit(f"bad entry for {u.get('name')!r} in {path}")
    return users


class Login(BaseModel):
    token: str


class Verdict(BaseModel):
    approve: bool


class Switch(BaseModel):
    on: bool


class Draft(BaseModel):
    model: str


class Rules(BaseModel):
    criteria: list[Criterion]


class Answer(BaseModel):
    decision: str | None


class Settled(BaseModel):
    decision: str
    note: str | None = None


class Steps(BaseModel):
    steps: list[str]


class Training(Steps):
    name: str
    cloud: str
    base: str
    agreed: bool = False
    anyway: bool = False


class Leave(BaseModel):
    leaving: str
    to: str


class Vendor(BaseModel):
    model: str


class Served(BaseModel):
    served_as: str


class PolicyText(BaseModel):
    model: str
    text: str
    owner: str = ""


class Book(BaseModel):
    rules: list[rulebook.Rule]


class Outage(BaseModel):
    provider: str
    down: bool


class User(BaseModel):
    name: str
    role: Literal["executive", "reviewer", "approver", "admin"]


def create_console(
    p: Platform, users: list[dict[str, str]], secure: bool = True, demo: Any = None, sso: Any = None
) -> FastAPI:
    app = FastAPI(title="Agent console", docs_url=None, redoc_url=None, openapi_url=None)
    key = p.store.cipher.mac("console-session").encode()
    by_name = {u["name"]: u for u in users}

    def sign(payload: str) -> str:
        return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()

    def log(user: User, action: str, target: str | None = None) -> None:
        p.store.write(audit.insert().values(at=now(), who=user.name, role=user.role, action=action, target=target))

    def signed_in(request: Request) -> User:
        try:
            body, mark = request.cookies["session"].rsplit(".", 1)
            if not hmac.compare_digest(mark, sign(body)):
                raise ValueError
            claims = json.loads(base64.urlsafe_b64decode(body))
            if claims.get("sso") and sso and claims["until"] >= time.time():
                return User(name=claims["name"], role=claims["role"])
            entry = by_name[claims["name"]]  # a person who was removed is out at once
            if claims["until"] < time.time() or claims["print"] != entry["token_sha256"][:16]:
                raise ValueError
        except (KeyError, ValueError) as e:
            raise HTTPException(401, "sign in first") from e
        return User(name=entry["name"], role=entry["role"])

    def may(what: str):
        def check(user: Annotated[User, Depends(signed_in)]) -> User:
            if what not in ROLES[user.role]:
                raise HTTPException(403, f"the {user.role} role may not do this")
            return user

        return Depends(check)

    @app.middleware("http")
    async def protect(request: Request, call_next):
        # A page on another site cannot set this header, so it cannot act with someone's session.
        if request.method == "POST" and request.url.path.startswith("/api/") and not request.headers.get("x-console"):
            return JSONResponse({"detail": "missing x-console header"}, 403)
        r = await call_next(request)
        if not request.url.path.startswith("/v1/"):
            r.headers["content-security-policy"] = (
                "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
                "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")  # fmt: skip
            r.headers["x-content-type-options"] = "nosniff"
            r.headers["referrer-policy"] = "no-referrer"
            r.headers["cache-control"] = "no-store"
        return r

    @app.exception_handler(Refused)
    async def refused(_request, e: Refused):
        return JSONResponse({"detail": str(e)}, 409)

    @app.exception_handler(ValueError)
    async def not_valid(_request, e: ValueError):
        return JSONResponse({"detail": str(e)}, 400)

    # -- signing in ------------------------------------------------------------------------

    @app.post("/api/login")
    def login(body: Login, response: Response):
        found = None
        for u in users:  # compare with all of them, so timing says nothing
            if hmac.compare_digest(u["token_sha256"], _digest(body.token)):
                found = u
        if found is None:
            time.sleep(0.3)
            raise HTTPException(401, "that token is not valid")
        claims = {"name": found["name"], "until": time.time() + SESSION_S, "print": found["token_sha256"][:16]}
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
        response.set_cookie("session", f"{payload}.{sign(payload)}", max_age=SESSION_S, httponly=True, secure=secure,
                            samesite="strict")  # fmt: skip
        log(User(name=found["name"], role=found["role"]), "signed in")
        return {"name": found["name"], "role": found["role"]}

    @app.get("/api/signin")
    def ways_in():
        return {"sso": sso is not None}

    def remember(response: Response, name: str, value: dict[str, Any], seconds: int, same_site: str) -> None:
        payload = base64.urlsafe_b64encode(json.dumps(value).encode()).decode()
        response.set_cookie(name, f"{payload}.{sign(name + payload)}", max_age=seconds, httponly=True, secure=secure,
                            samesite=same_site)  # fmt: skip

    @app.get("/api/sso/start")
    def sso_start():
        if sso is None:
            raise HTTPException(404)
        url, kept = sso.begin()
        r = RedirectResponse(url, 302)
        # Lax, because the browser comes back from the provider's site.
        remember(r, "sso", kept | {"until": time.time() + 600}, 600, "lax")
        return r

    @app.get("/api/sso/callback")
    def sso_back(request: Request, code: str = "", state: str = "", error: str = ""):
        if sso is None:
            raise HTTPException(404)
        try:
            body, mark = request.cookies["sso"].rsplit(".", 1)
            kept = json.loads(base64.urlsafe_b64decode(body)) if hmac.compare_digest(mark, sign("sso" + body)) else {}
        except (KeyError, ValueError):
            kept = {}
        if kept.get("until", 0) < time.time():
            kept = {}
        try:
            if error:
                raise Refused("the identity provider refused the sign-in")
            who = sso.finish(code, state, kept)
        except Refused as e:
            r = RedirectResponse("/?" + urlencode({"problem": str(e)}), 302)
            r.delete_cookie("sso")
            return r
        r = RedirectResponse("/", 302)
        r.delete_cookie("sso")
        payload = base64.urlsafe_b64encode(
            json.dumps(who | {"sso": True, "until": time.time() + SSO_SESSION_S}).encode()
        ).decode()
        r.set_cookie(
            "session",
            f"{payload}.{sign(payload)}",
            max_age=SSO_SESSION_S,
            httponly=True,
            secure=secure,
            samesite="strict",
        )
        log(User(**who), "signed in", "single sign-on")
        return r

    @app.post("/api/logout")
    def logout(response: Response):
        response.delete_cookie("session")
        return {}

    @app.get("/api/me")
    def me(user: Annotated[User, Depends(signed_in)]):
        return {"name": user.name, "role": user.role, "may": sorted(ROLES[user.role]), "agent": p.adapter.name,
                "simulated": p.simulated, "demo": demo is not None}  # fmt: skip

    # -- totals only: no customer content --------------------------------------------------

    @app.get("/api/overview")
    def overview(user: Annotated[User, may("overview")]):
        return data.overview(p)

    @app.get("/api/feeds")
    def feeds(user: Annotated[User, may("overview")]):
        return flow.feeds(p)

    @app.get("/api/changes")
    def changes(user: Annotated[User, may("overview")]):
        return flow.changes(p)

    @app.get("/api/models")
    def models(user: Annotated[User, may("overview")]):
        return data.models(p)

    @app.get("/api/reliability")
    def reliability(user: Annotated[User, may("overview")]):
        return data.reliability(p) | {"outages": sorted(demo.outages) if demo else None}

    @app.get("/api/waste")
    def waste(user: Annotated[User, may("overview")]):
        return data.waste(p)

    @app.get("/api/releases")
    def releases(user: Annotated[User, may("overview")]):
        return data.releases(p)

    @app.get("/api/whatif")
    def whatif(user: Annotated[User, may("overview")]):
        return data.whatif_screen(p)

    @app.post("/api/whatif/estimate")
    def whatif_estimate(body: Change, user: Annotated[User, may("overview")]):
        return data.whatif_estimate(p, body)

    @app.post("/api/whatif/test")
    def whatif_test(body: Change, user: Annotated[User, may("release")]):
        """Costs model calls, so not everyone may. It never touches what is live."""
        started = data.whatif_test(p, body)
        log(user, "started what-if test", started["config"])
        if demo:
            demo.replay(p.settings)
        return started

    @app.get("/api/modelday")
    def model_day(user: Annotated[User, may("overview")]):
        return data.model_day(p) | {"can_launch": demo is not None}

    @app.get("/api/modelday/{day_id}/cases")
    def model_day_cases(day_id: str, user: Annotated[User, may("traces")]):
        log(user, "viewed new-model cases", day_id)
        return modelday.cases(p, day_id)

    # -- rubrics, written from customer content -------------------------------------------

    @app.get("/api/rubrics")
    def rubrics(user: Annotated[User, may("review")]):
        return data.rubrics(p)

    @app.post("/api/rubrics")
    def draft_rubric(body: Draft, user: Annotated[User, may("review")]):
        rubric_id = rubric.draft(p, body.model, user.name)
        log(user, "drafted rubric from past tasks", rubric_id)
        return {"id": rubric_id}

    @app.post("/api/rubrics/{rubric_id}")
    def edit_rubric(rubric_id: str, body: Rules, user: Annotated[User, may("review")]):
        rubric.edit(p, rubric_id, body.criteria, user.name)
        log(user, "edited rubric", rubric_id)
        return {}

    @app.post("/api/rubrics/{rubric_id}/approve")
    def approve_rubric(rubric_id: str, user: Annotated[User, may("release")]):
        rubric.approve(p, rubric_id, user.name)
        log(user, "approved rubric", rubric_id)
        return {}

    # -- the daily list, invented cases, business results, evidence ------------------------

    @app.get("/api/today")
    def today(user: Annotated[User, may("overview")]):
        return ops.today(p)

    @app.post("/api/alerts/{alert_id}/seen")
    def alert_seen(alert_id: str, user: Annotated[User, may("review")]):
        ops.seen(p, alert_id, user.name)
        log(user, "closed alert", alert_id)
        return {}

    @app.get("/api/edges")
    def edge_cases(user: Annotated[User, may("review")]):
        return {
            "cases": edges.listing(p),
            "decisions": p.adapter.domain.decisions,
            "rulebook": rulebook.current(p) is not None,
        }

    @app.post("/api/edges/invent")
    def invent(user: Annotated[User, may("review")]):
        made = edges.invent(p, user.name)
        log(user, "invented cases", str(made))
        return {"made": made}

    @app.post("/api/edges/test")
    def test_edges(user: Annotated[User, may("review")]):
        return edges.test(p)

    @app.post("/api/edges/{task_id}")
    def confirm_edge(task_id: str, body: Answer, user: Annotated[User, may("review")]):
        edges.confirm(p, task_id, body.decision, user.name)
        log(user, "decided invented case", task_id)
        return {}

    @app.get("/api/business")
    def business_results(user: Annotated[User, may("overview")]):
        return business.results(p)

    @app.post("/api/business")
    def business_inputs(body: business.Inputs, user: Annotated[User, may("release")]):
        business.save(p, body, user.name)
        log(user, "changed business figures")
        return {}

    @app.get("/api/evidence")
    def evidence_pack(user: Annotated[User, may("release")], days: int = 90):
        pack = evidence.build(p, days, user.name)
        log(user, "downloaded evidence pack", f"{days} days")
        return Response(pack, media_type="application/zip",
                        headers={"content-disposition": f'attachment; filename="evidence-{p.adapter.name}.zip"'})  # fmt: skip

    # -- own models for narrow steps ------------------------------------------------------

    @app.get("/api/specialists")
    def specialists(user: Annotated[User, may("overview")]):
        found = specialist.steps(p)
        return {"steps": found, "models": specialist.listing(p), "cases_per_month": worth.monthly_cases(p),
                "clouds": {k: {"approved": c.approved_for_customer_data, "api": c.api, "bases": list(c.base_models)}
                           for k, c in specialist.clouds(p).items()}}  # fmt: skip

    @app.post("/api/specialists/offers")
    def offers(body: Steps, user: Annotated[User, may("overview")]):
        return specialist.offers(p, body.steps)

    @app.post("/api/specialists/examples")
    def training_file(body: Steps, user: Annotated[User, may("release")]):
        rows, used = specialist.examples(p, body.steps)
        log(user, "downloaded training examples", f"{len(rows)} from {len(used)} tasks")
        return Response(specialist.as_files(p, rows)[0], media_type="application/jsonl",
                        headers={"content-disposition": 'attachment; filename="training.jsonl"'})  # fmt: skip

    @app.post("/api/specialists")
    def train(body: Training, user: Annotated[User, may("release")]):
        id_ = specialist.create(p, body.name, body.steps, body.cloud, body.base, user.name, body.agreed, body.anyway)
        log(user, "sent examples for training", f"{body.name} at {body.cloud}")
        return {"id": id_}

    @app.post("/api/specialists/{id_}/register")
    def register(id_: str, body: Served, user: Annotated[User, may("release")]):
        specialist.register(p, id_, body.served_as)
        log(user, "registered own model", id_)
        return {}

    @app.get("/api/moves")
    def big_moves(user: Annotated[User, may("overview")]):
        p.reload_catalog()
        models = [
            {"name": k, "provider": m.provider, "approved": m.approved_for_customer_data}
            for k, m in p.catalog.models.items()
        ]
        return {
            "moves": moves.listing(p),
            "models": models,
            "terms": moves.terms(p).model_dump() | {"needed": moves.needed(moves.terms(p))},
        }

    @app.post("/api/moves/leave")
    def leave(body: Leave, user: Annotated[User, may("release")]):
        id_ = moves.ask_leave(p, body.leaving, body.to, user.name)
        log(user, "asked for a test without", f"{body.leaving}, with {body.to}")
        return {"id": id_}

    @app.post("/api/moves/accept")
    def accept(body: Vendor, user: Annotated[User, may("release")]):
        id_ = moves.ask_accept(p, body.model, user.name)
        log(user, "asked for an acceptance test", body.model)
        return {"id": id_}

    @app.get("/api/worth")
    def net_benefit(user: Annotated[User, may("overview")]):
        return worth.ledger(p)

    # -- connectors ----------------------------------------------------------------------

    @app.get("/api/connectors")
    def connections(user: Annotated[User, may("review")]):
        kinds = [{"type": s.name, "title": s.title, "group": s.group, "gives": s.gives, "settings": [*s.settings, *s.free],
                  "secrets": s.secrets, "fields": s.fields, "note": s.note} for s in SPECS.values()]  # fmt: skip
        kinds.append({"type": "sql", "title": "Database (SQL)", "group": "Data and BI", "gives": ["outcomes", "signals"],
                      "settings": ["query"], "secrets": ["url"], "fields": {},
                      "note": "Postgres, Redshift, Snowflake, BigQuery, Databricks, MySQL. "
                              "Use an account that may only read."})  # fmt: skip
        return {"kinds": kinds, "connections": connectors.listing(p), "decisions": p.adapter.domain.decisions}

    @app.post("/api/connectors")
    def add_connection(body: Connection, user: Annotated[User, may("release")]):
        connectors.save(p, body, user.name)
        log(user, "saved connection", body.name)
        return {}

    @app.post("/api/connectors/test")
    def test_connection(body: Connection, user: Annotated[User, may("release")]):
        log(user, "tested connection", body.name)
        return connectors.preview(p, body)

    @app.post("/api/connectors/{name}/sync")
    def sync_connection(name: str, user: Annotated[User, may("release")]):
        log(user, "synced connection", name)
        return connectors.sync(p, name)

    @app.post("/api/connectors/{name}/remove")
    def remove_connection(name: str, user: Annotated[User, may("release")]):
        connectors.remove(p, name)
        log(user, "removed connection", name)
        return {}

    @app.post("/api/connectors/{name}/read")
    def read_document(name: str, user: Annotated[User, may("review")]):
        return {"text": connectors.document(p, name)}

    @app.get("/api/hints")
    def hints(user: Annotated[User, may("review")]):
        log(user, "viewed hints")
        return {"tasks": connectors.to_look_at(p), "decisions": p.adapter.domain.decisions}

    @app.post("/api/hints/{task_id}")
    def settle(task_id: str, body: Settled, user: Annotated[User, may("review")]):
        connectors.settle(p, task_id, body.decision, user.name, body.note)
        log(user, "verified outcome", task_id)
        return {}

    # -- the rulebook ---------------------------------------------------------------------

    @app.get("/api/rulebook")
    def rulebooks(user: Annotated[User, may("review")]):
        return data.rulebooks(p)

    @app.post("/api/rulebook")
    def draft_rulebook(body: PolicyText, user: Annotated[User, may("review")]):
        book_id = rulebook.draft(p, body.model, body.text, body.owner, user.name)
        log(user, "drafted rulebook from a policy", book_id)
        return {"id": book_id}

    @app.post("/api/rulebook/{book_id}")
    def edit_rulebook(book_id: str, body: Book, user: Annotated[User, may("review")]):
        rulebook.edit(p, book_id, body.rules, user.name)
        log(user, "edited rulebook", book_id)
        return {}

    @app.post("/api/rulebook/{book_id}/approve")
    def approve_rulebook(book_id: str, user: Annotated[User, may("release")]):
        rulebook.approve(p, book_id, user.name)
        log(user, "approved rulebook", book_id)
        return {}

    # -- customer content ------------------------------------------------------------------

    @app.get("/api/traces")
    def traces(user: Annotated[User, may("traces")], page: int = 0, only: str = "all", setup: str = ""):
        return data.traces(p, max(0, page), only, setup)

    @app.get("/api/traces/{run_id}")
    def trace(run_id: str, user: Annotated[User, may("traces")]):
        try:
            found = data.trace(p, run_id)
        except KeyError as e:
            raise HTTPException(404, "no such trace") from e
        log(user, "viewed trace", run_id)
        return found

    @app.get("/api/holds")
    def holds(user: Annotated[User, may("review")]):
        return data.holds(p)

    @app.post("/api/holds/{hold_id}/reveal")
    def reveal(hold_id: str, user: Annotated[User, may("review")]):
        """The exact arguments, personal data included. Lists show them redacted."""
        try:
            found = data.hold_arguments(p, hold_id)
        except KeyError as e:
            raise HTTPException(404, "no such action") from e
        log(user, "revealed arguments", hold_id)
        return found

    @app.post("/api/holds/{hold_id}")
    def rule(hold_id: str, body: Verdict, user: Annotated[User, may("review")]):
        decide_hold(p.store, hold_id, body.approve, user.name)
        log(user, "allowed action" if body.approve else "refused action", hold_id)
        return {}

    # -- changes to what is live -----------------------------------------------------------

    @app.post("/api/releases/{decision_id}/approve")
    def release(decision_id: str, user: Annotated[User, may("release")]):
        p.reload_catalog()
        r = rollout.start(p.store, decision_id, user.name, rollout.load(p.settings.rollout_policy))
        log(user, "approved release", f"{decision_id} ({r['config_id']})")
        return {"config": r["config_id"], "share": r["share"]}

    @app.post("/api/rollback")
    def back(user: Annotated[User, may("release")]):
        live = rollback(p.store)
        log(user, "rolled back", live or "as-is")
        return {"live": live}

    @app.post("/api/passthrough")
    def passthrough(body: Switch, user: Annotated[User, may("release")]):
        p.store.write(registry.update().values(passthrough=body.on))
        log(user, "passthrough on" if body.on else "passthrough off")
        return {}

    @app.get("/api/audit")
    def audit_log(user: Annotated[User, may("audit")]):
        return data.audit_log(p)

    if demo:

        @app.post("/api/demo/launch")
        def launch(user: Annotated[User, may("release")]):
            demo.launch(p.settings)
            log(user, "simulated a model launch")
            return {}

        @app.post("/api/demo/outage")
        def outage(body: Outage, user: Annotated[User, may("release")]):
            demo.set_outage(body.provider, body.down)
            log(user, "simulated outage on" if body.down else "simulated outage off", body.provider)
            return {}

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app

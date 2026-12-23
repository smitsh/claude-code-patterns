import json

import pytest
from fastapi.testclient import TestClient

from adapters.demo.data import make_ticket
from adapters.demo.scenario import outcome_row
from console.app import create_console, new_user
from core.store import audit, hold, run
from replay.capture import add_outcomes

TOKENS = {r: f"token-for-{r}" for r in ("executive", "reviewer", "approver", "admin")}


@pytest.fixture
def users():
    from console.app import _digest

    return [{"name": f"The {r}", "role": r, "token_sha256": _digest(t)} for r, t in TOKENS.items()]


@pytest.fixture
def sign_in(world, users):
    app = create_console(world.p, users, secure=False)

    def go(role):
        c = TestClient(app, headers={"x-console": "1"})
        assert c.post("/api/login", json={"token": TOKENS[role]}).status_code == 200
        return c

    go.app = app
    return go


def test_nothing_without_signing_in(world, sign_in):
    c = TestClient(sign_in.app, headers={"x-console": "1"})
    paths = [r.path for r in sign_in.app.routes if getattr(r, "path", "").startswith("/api/") and "GET" in r.methods]
    # The page itself must know how to sign in, and the identity provider sends people back before they have a session.
    public = {"/api/signin", "/api/sso/start", "/api/sso/callback"}
    assert len(paths) >= 9 and public <= set(paths)
    for path in set(paths) - public:
        assert c.get(path.replace("{run_id}", "x")).status_code == 401, path
    assert c.get("/api/signin").json() == {"sso": False}
    assert c.get("/api/sso/start").status_code == c.get("/api/sso/callback").status_code == 404
    assert c.post("/api/login", json={"token": "wrong"}).status_code == 401
    c.cookies.set("session", "eyJuYW1lIjogIlRoZSBhZG1pbiJ9.0000")
    assert c.get("/api/me").status_code == 401


def test_roles(sign_in):
    may = {"executive": ["overview"], "reviewer": ["overview", "traces", "holds"],
           "approver": ["overview", "traces", "holds"], "admin": ["overview", "traces", "holds", "audit"]}  # fmt: skip
    for role, screens in may.items():
        c = sign_in(role)
        for s in ("overview", "traces", "holds", "audit"):
            assert (c.get("/api/" + s).status_code == 200) is (s in screens), (role, s)
        assert (c.post("/api/passthrough", json={"on": False}).status_code == 200) is (role in ("approver", "admin"))


def test_another_site_cannot_act_with_a_session(sign_in):
    c = sign_in("admin")
    del c.headers["x-console"]
    assert c.post("/api/passthrough", json={"on": True}).status_code == 403
    r = c.get("/")
    assert "default-src 'none'" in r.headers["content-security-policy"]


def test_removing_someone_ends_their_session(world, users, sign_in):
    c = sign_in("reviewer")
    fewer = create_console(world.p, [u for u in users if u["role"] != "reviewer"], secure=False)
    assert TestClient(fewer, cookies=dict(c.cookies)).get("/api/me").status_code == 401


def test_personal_details_are_hidden_until_revealed_and_that_is_logged(world, sign_in):
    g = world.adapter.domain.guards[1]
    hold_id = world.guards._record(None, g, "issue_refund", {"customer_name": "Maria Lopez", "amount": 200}, "pending")
    c = sign_in("reviewer")
    assert "Maria" not in c.get("/api/holds").text and "200" in c.get("/api/holds").text
    assert c.post(f"/api/holds/{hold_id}/reveal", json={}).json()["arguments"]["customer_name"] == "Maria Lopez"
    assert c.post(f"/api/holds/{hold_id}", json={"approve": True}).status_code == 200
    assert c.post(f"/api/holds/{hold_id}", json={"approve": False}).status_code == 409
    [h] = world.rows(hold)
    assert (h["status"], h["decided_by"]) == ("approved", "The reviewer")
    actions = [a["action"] for a in world.rows(audit)]
    assert actions == ["signed in", "revealed arguments", "allowed action"]


def test_overview_adds_up(world, sign_in):
    tickets = [make_ticket(n) for n in range(4)]
    for t in tickets:
        world.live(t)
    add_outcomes(world.store, world.adapter, map(outcome_row, tickets[:3]), "test")
    o = sign_in("executive").get("/api/overview").json()
    runs = world.rows(run)
    assert o["total"]["tasks"] == 4 and o["ungraded"] == 1
    assert o["total"]["cost"] == pytest.approx(sum(r["cost"] for r in runs))
    assert sum(d["before"] for d in o["days"]) == pytest.approx(o["total"]["cost"])
    assert o["proven"] is None and o["saving"] is None  # nothing released, so nothing is claimed
    assert "ORD-" not in json.dumps(o)
    c = sign_in("admin")
    for path in ("waste", "models", "reliability", "releases", "traces?only=failed", f"traces/{runs[0]['run_id']}"):
        assert c.get("/api/" + path).status_code == 200, path
    assert c.get("/api/traces/nope").status_code == 404
    assert "viewed trace" in {a["action"] for a in world.rows(audit)}


def test_user_tokens_are_not_stored():
    text = new_user("Ana", "approver")
    token = text.split("\n")[1].removeprefix("# ")
    assert len(token) > 30 and text.count(token) == 1
    with pytest.raises(ValueError):
        new_user("Ana", "king")

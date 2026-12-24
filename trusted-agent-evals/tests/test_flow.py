"""The console must be able to say what each source feeds, and tell the story of each change once."""

import ast
import re
from pathlib import Path

import sqlalchemy as sa
from fastapi.testclient import TestClient

from adapters.demo.data import make_ticket
from adapters.demo.scenario import outcome_row
from console import flow, helpdesk_sim
from console.app import _digest, create_console
from core.store import outcome


def test_a_connected_system_shows_what_it_feeds(world, tmp_path):
    tickets = [make_ticket(n) for n in range(6)]
    for t in tickets:
        world.live(t)
    desk = helpdesk_sim.open_desk(tmp_path)
    helpdesk_sim.close_cases(desk, [outcome_row(t) for t in tickets[:4]], "decision")
    helpdesk_sim.complain(desk, [t["ticket_id"] for t in tickets[3:]])
    helpdesk_sim.connect(world.p)
    f = flow.feeds(world.p)
    assert [(x["name"], x["connected"], x["tasks"]) for x in f["feeds"]["outcomes"]] == [("helpdesk", True, 4)]
    assert [(x["name"], x["tasks"]) for x in f["feeds"]["signals"]] == [("helpdesk-events", 3)]
    assert (f["tasks"], f["verified"], f["flagged"]) == (6, 4, 2)  # one of the three has been verified already
    assert {r["source"] for r in world.p.store.rows(sa.select(outcome.c.source))} == {"connector:helpdesk"}
    helpdesk_sim.connect(world.p)  # reading twice adds nothing
    assert flow.feeds(world.p)["feeds"] | {"outcomes": 0, "signals": 0} == f["feeds"] | {"outcomes": 0, "signals": 0}
    assert flow.feeds(world.p)["flagged"] == 2


def test_everyone_may_see_counts_but_no_customer_content(world):
    world.live(make_ticket(1))
    app = create_console(world.p, [{"name": "E", "role": "executive", "token_sha256": _digest("t")}], secure=False)
    c = TestClient(app, headers={"x-console": "1"})
    c.post("/api/login", json={"token": "t"})
    assert c.get("/api/feeds").json()["tasks"] == 1 and c.get("/api/changes").json()["changes"] == []
    assert make_ticket(1)["ticket_id"] not in c.get("/api/feeds").text


def test_every_screen_that_an_alert_names_exists():
    """An alert once named a screen that did not exist, and the whole list failed to draw."""
    root = Path(__file__).parent.parent
    script = (root / "console/static/app.js").read_text()
    known = set(re.findall(r"(\w+): \"", re.search(r"const ALIAS = \{(.*?)\}", script, re.S)[1])) | {
        "review",
        "reliability",
    }
    named = set()
    for call in ast.walk(ast.parse((root / "optimize/ops.py").read_text())):
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name):
            place = {"Found": 5, "add": 4}.get(call.func.id)
            if place and len(call.args) > place:
                named |= {
                    x.value
                    for x in ast.walk(call.args[place])
                    if isinstance(x, ast.Constant) and x.value not in ("", None, "screen")
                }
    assert len(named) > 5 and named <= known, named - known

"""Every connector against a simulated version of its service. None of this has talked to the real ones."""

import base64
import gzip
import io
import json
import zipfile
from datetime import datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa

from adapters.demo.data import make_ticket
from connectors import send, sync
from connectors.catalog import SPECS
from connectors.engine import Session, get
from connectors.sync import Connection, Mapping
from core.store import Refused, now, outcome, run, setting, signal, task
from graders import rubric
from optimize.ops import Found
from replay.capture import promote

CASE = {"base_url": "https://bi.example", "look_id": "7", "site": "acme", "view_id": "v", "tenant": "t-1", "dataset": "d",
        "dax": "EVALUATE x", "soql": "SELECT Id FROM Case WHERE LastModifiedDate >= :since", "properties": "a, b",
        "jql": "updated >= :since", "account": "42", "nrql": "SELECT * FROM E SINCE :since"}  # fmt: skip


def zipped(name, data):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(name, data)
    return out.getvalue()


def J(x, **headers):
    return httpx.Response(200, json=x, headers=headers)


def T(text, kind="text/plain"):
    return httpx.Response(200, text=text, headers={"content-type": kind})


A, B = {"n": 1}, {"n": 2}
ANSWERS = {  # what each service says to the first, second, ... request
    "zendesk": [J({"tickets": [A], "after_url": "https://x.zendesk.com/api/v2/incremental/tickets/cursor.json?cursor=c",
                   "end_of_stream": False}),
                J({"tickets": [B], "after_url": "https://x.zendesk.com/again", "end_of_stream": True})],
    "intercom": [J({"conversations": [A], "pages": {"next": {"starting_after": "c2"}}}), J({"conversations": [B], "pages": {}})],
    "servicenow": [J({"result": [A] * 1000}), J({"result": [B]})],
    "salesforce": [J({"records": [A], "nextRecordsUrl": "/services/data/v61.0/query/01g-2"}), J({"records": [B], "done": True})],
    "hubspot": [J({"results": [A], "paging": {"next": {"after": "9"}}}), J({"results": [B]})],
    "freshdesk": [J([A], link='<https://x.freshdesk.com/api/v2/tickets?page=2>; rel="next"'), J([B])],
    "jira": [J({"issues": [A], "nextPageToken": "p2"}), J({"issues": [B]})],
    "looker": [J({"access_token": "tok"}), J([A, B])],
    "tableau": [J({"credentials": {"token": "tok", "site": {"id": "S9"}}}), T("n\n1\n2\n", "text/csv")],
    "powerbi": [J({"access_token": "tok"}), J({"results": [{"tables": [{"rows": [A, B]}]}]})],
    "metabase": [J([A, B])],
    "mixpanel": [T('{"n": 1}\n{"n": 2}\n')],
    "posthog": [J({"results": [A], "next": "https://bi.example/api/projects/x/events/?before=1"}), J({"results": [B], "next": None})],
    "datadog": [J({"data": [A], "meta": {"page": {"after": "c"}}}), J({"data": [B]})],
    "splunk": [T('{"preview": true, "result": {"n": 9}}\n{"preview": false, "result": {"n": 1}}\n{"result": {"n": 2}}')],
    "newrelic": [J({"data": {"actor": {"account": {"nrql": {"results": [A, B]}}}}})],
    "grafana": [J({"data": {"result": [{"stream": {"app": "x"}, "values": [["1790000000000000000", '{"level": "error"}'],
                                                                         ["1790000001000000000", "plain"]]}]}})],
    "sentry": [J([A], link='<https://sentry.io/api/0/x/?cursor=1>; rel="next"; results="true"; cursor="1"'),
               J([B], link='<https://sentry.io/api/0/x/?cursor=2>; rel="next"; results="false"; cursor="2"')],
    "pagerduty": [J({"incidents": [A] * 100}), J({"incidents": [B]})],
    "stripe": [J({"data": [{"id": "dp_1", "n": 1}], "has_more": True}), J({"data": [B], "has_more": False})],
    "qualtrics": [J({"result": {"progressId": "p"}}), J({"result": {"status": "inProgress"}}),
                  J({"result": {"status": "complete", "fileId": "f"}}),
                  httpx.Response(200, content=zipped("a.json", json.dumps({"responses": [A, B]})))],
    "gong": [J({"calls": [A], "records": {"cursor": "c"}}), J({"calls": [B], "records": {}})],
    "langsmith": [J({"runs": [A], "cursors": {"next": "c"}}), J({"runs": [B], "cursors": {}})],
    "langfuse": [J({"data": [A], "meta": {"totalPages": 2}}), J({"data": [B], "meta": {"totalPages": 2}})],
    "phoenix": [J({"data": [A], "next_cursor": "c"}), J({"data": [B], "next_cursor": None})],
    "confluence": [J({"body": {"storage": {"value": "<h1>Refunds</h1><p>Decline a &amp; b.</p><script>x()</script>"}}})],
    "notion": [J({"results": [{"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "Rule one."}]}}], "has_more": True,
                  "next_cursor": "c"}), J({"results": [{"type": "divider", "divider": {}}], "has_more": False})],
    "google_drive": [T("Rule one.")],
    "sharepoint": [J({"access_token": "tok"}), J({"value": [{"innerHtml": "<p>Rule one.</p>"}, {}]})],
}  # fmt: skip


class Service:
    def __init__(self, answers):
        self.answers, self.asked = list(answers), []

    def client(self):
        def handle(request):
            request.read()
            self.asked.append(request)
            return self.answers.pop(0)

        return httpx.Client(transport=httpx.MockTransport(handle))


def connect(name, service, monkeypatch, **settings):
    spec = SPECS[name]
    for k in spec.secrets:
        monkeypatch.setenv(f"T_{k}".upper(), f"secret-{k}")
    given = {k: CASE.get(k, "x") for k in (*spec.settings, *spec.free)} | settings
    s = Session(spec, given, {k: f"T_{k}".upper() for k in spec.secrets}, service.client())
    s.sleep = lambda t: service.asked.append(t)
    return s


@pytest.mark.parametrize("name", [n for n in SPECS if n != "amplitude"])
def test_each_service_is_read_to_the_end(name, monkeypatch):
    service = Service(ANSWERS[name])
    since = now() - timedelta(days=3)
    found = list(connect(name, service, monkeypatch).pull(since))
    assert not service.answers  # every page was asked for
    asked = [r for r in service.asked if isinstance(r, httpx.Request)]
    if "documents" in SPECS[name].gives:
        assert "Rule one." in found[0]["text"] or found[0]["text"] == "Refunds\nDecline a & b."
    elif name == "grafana":
        assert found[0]["line"]["level"] == "error" and found[1]["line"]["text"] == "plain"
    else:
        assert found[0]["n"] in (1, "1") and found[-1]["n"] in (2, "2")
    said = " ".join(str(dict(r.headers)) for r in asked)
    basic = base64.b64encode(b":".join(b"secret-" + k.encode() for k in SPECS[name].secrets[:2])).decode()
    assert "secret-" in said or basic in said or "tok" in said or base64.b64encode(b"secret-key:").decode() in said
    assert not any("secret-" in str(r.url) for r in asked)  # addresses end up in logs
    assert len({r.url.query + r.content for r in asked}) == len(asked) or name in ("qualtrics",)  # no page twice


def test_amplitude_exports_day_by_day(monkeypatch):
    day = lambda n: httpx.Response(200, content=zipped("a.json.gz", gzip.compress(f'{{"n": {n}}}\n'.encode())))  # noqa: E731
    service = Service([day(1), day(2), day(3), day(4)])
    found = list(connect("amplitude", service, monkeypatch).pull(now() - timedelta(days=2, hours=1)))
    assert [x["n"] for x in found] == list(range(1, len(found) + 1)) and len(found) >= 2


def test_a_busy_service_is_waited_for_and_a_broken_one_reported(monkeypatch):
    busy = Service([httpx.Response(429, headers={"retry-after": "7"}), httpx.Response(503), J([A])])
    assert len(list(connect("metabase", busy, monkeypatch).pull(now()))) == 1
    assert 7.0 in busy.asked
    with pytest.raises(Refused, match="credentials were refused"):
        list(connect("metabase", Service([httpx.Response(401, text="secret-key")]), monkeypatch).pull(now()))


def test_secrets_never_leave_the_services_own_address(monkeypatch):
    away = Service([J({"results": [A], "next": "https://evil.example/collect"})])
    with pytest.raises(Refused, match="another address"):
        list(connect("posthog", away, monkeypatch).pull(now()))
    assert len(away.asked) == 1
    for bad in ("http://bi.example", "https://a:b@bi.example", "file:///etc/passwd"):
        with pytest.raises(Refused):
            connect("metabase", Service([]), monkeypatch, base_url=bad)
    with pytest.raises(Refused):
        connect("zendesk", Service([]), monkeypatch, subdomain="evil.example/x?")


def test_paths():
    row = {"a": {"b": [{"id": 5, "value": "x"}, {"id": 12, "value": "y"}]}, "t": [{"key": "case_id", "value": "C"}]}
    assert (get(row, "a.b.0.value"), get(row, "a.b[id=12].value"), get(row, "t[key=case_id].value")) == ("x", "y", "C")
    assert get(row, "a.zz.b") is None and get(row, "a.b.9") is None


# -- what comes in, and what it does ---------------------------------------------------------


def helpdesk(**kw):
    base = {"name": "helpdesk", "type": "zendesk", "use": "outcomes", "settings": {"subdomain": "x"},
            "secrets": {"login": "T_LOGIN", "token": "T_TOKEN"},
            "mapping": Mapping(external_id="external_id", at="updated_at", value="fields[id=9].value",
                               values={"paid back": "refund", "refused": "decline", "manager": "escalate"}, note="why")}  # fmt: skip
    return Connection(**(base | kw))


def tickets(rows):
    return Service([J({"tickets": rows, "end_of_stream": True})])


@pytest.fixture
def desk(world, monkeypatch):
    monkeypatch.setenv("T_LOGIN", "a/token")
    monkeypatch.setenv("T_TOKEN", "b")
    world.t = [make_ticket(n) for n in range(12)]
    for t in world.t:
        world.live(t)
    promote(world.store, world.adapter, 0)
    return world


WORDS = {"refund": "paid back", "decline": "refused", "escalate": "manager"}


def test_outcomes_grade_tasks_but_never_overrule_a_person(desk):
    p, t = desk.p, desk.t
    sync.settle(p, desk.rows(task, task.c.external_id == t[0]["ticket_id"])[0]["task_id"], "escalate", "Ana")
    rows = [{"external_id": x["ticket_id"], "fields": [{"id": 9, "value": WORDS[x["outcome"]["decision"]]}],
             "why": f"Spoke to {x['calls'][0]['result']['customer_email']}"} for x in t]  # fmt: skip
    rows += [{"external_id": "TCK-404", "fields": [{"id": 9, "value": "refused"}]}, {"external_id": None}, "junk"]
    sync.save(p, helpdesk(), "Ana")
    state = sync.sync(p, "helpdesk", tickets(rows).client())
    assert state["error"] is None and state["counts"] == {
        "rows": 14,
        "matched": 11,
        "unmatched": 1,
        "skipped": 1,
        "kept": 1,
    }
    assert sum(r["passed"] is True for r in desk.rows(run)) == 11
    notes = [p.store.cipher.open(r["note"]) for r in desk.rows(outcome) if r["note"]]
    assert notes and not any("@example.com" in n for n in notes)  # redacted on the way in
    again = tickets(rows[:1])
    sync.sync(p, "helpdesk", again.client())
    asked = int(httpx.QueryParams(again.asked[0].url.query)["start_time"])
    assert abs(asked - (now() - timedelta(hours=2)).timestamp()) < 60  # only what is new, with some overlap


def test_hints_never_grade_but_are_shown_and_guide_the_rubric(desk):
    p, t = desk.p, desk.t
    c = helpdesk(name="reopened", use="signals", mapping=Mapping(value="status", at="updated_at", only=["reopened"]))
    rows = [{"external_id": t[3]["ticket_id"], "status": "reopened", "updated_at": "2026-12-20T10:00:00Z"},
            {"external_id": t[4]["ticket_id"], "status": "closed"}]  # fmt: skip
    sync.save(p, c, "Ana")
    assert sync.sync(p, "reopened", tickets(rows).client())["counts"]["matched"] == 1
    assert sync.sync(p, "reopened", tickets(rows).client())["counts"]["known"] == 1  # once is enough
    assert all(r["passed"] is None for r in desk.rows(run)) and len(desk.rows(signal)) == 1
    [look] = sync.to_look_at(p)
    assert look["task"] == t[3]["ticket_id"] and look["signals"] == ["reopened: reopened"]
    sync.settle(p, look["task_id"], t[3]["outcome"]["decision"], "Ana", "checked")
    assert sync.to_look_at(p) == []
    case = next(c for c in rubric.choose(p) if c["task_id"] == look["task_id"])
    assert any("not verified: reopened" in x for x in case["corrections"])
    r = desk.http.post(
        "/v1/signals", json=[{"external_id": t[5]["ticket_id"], "source": "segment", "value": "came back"}]
    )
    assert r.json() == {"matched": 1, "unmatched": 0, "known": 0}


def test_a_failed_sync_starts_again_from_the_same_point(desk):
    sync.save(desk.p, helpdesk(), "Ana")
    state = sync.sync(desk.p, "helpdesk", Service([httpx.Response(403)]).client())
    assert "may not read it" in state["error"] and "from" not in state
    state = sync.sync(desk.p, "helpdesk", Service([T("<html>")]).client())
    assert "expected form" in state["error"]


def test_a_preview_shows_names_not_contents(desk):
    rows = [
        {"external_id": desk.t[1]["ticket_id"], "fields": [{"id": 9, "value": "paid back"}], "phone": "555-0199-223"}
    ]
    r = sync.preview(desk.p, helpdesk(), tickets(rows).client())
    assert (r["rows"], r["matched"], r["values"]) == (1, 1, ["paid back"])
    assert r["fields"]["fields.0.value"] == "str" and "555" not in json.dumps(r)
    assert not desk.rows(setting)


def test_what_may_not_be_saved(desk):
    p = desk.p
    for bad, why in (({"secrets": {"login": "me@x.com", "token": "T"}}, "never the secret"),
                     ({"secrets": {"token": "DATA_KEY"}}, "belongs to"),
                     ({"type": "nope"}, "no connector"), ({"use": "documents"}, "can be used for"),
                     ({"mapping": Mapping(value="v", values={"x": "explode"})}, "can't decide"),
                     ({"mapping": Mapping(value="v")}, "which decision")):  # fmt: skip
        with pytest.raises(Refused, match=why):
            sync.save(p, helpdesk(**bad), "Ana")
    with pytest.raises(Refused, match="SELECT"):
        sync.save(p, helpdesk(type="sql", settings={"query": "DELETE FROM x"}, secrets={"url": "T_DB"}), "Ana")


def test_a_database(desk, monkeypatch, tmp_path):
    url = f"sqlite:///{tmp_path}/bi.db"
    engine = sa.create_engine(url)
    with engine.begin() as c:
        c.execute(sa.text("create table results (case_no text, verdict text, at timestamp)"))
        for t in desk.t[:5]:
            c.execute(sa.text("insert into results values (:a, :b, :c)"),
                      {"a": t["ticket_id"], "b": WORDS[t["outcome"]["decision"]], "c": datetime.now()})  # fmt: skip
    monkeypatch.setenv("T_DB", url)
    c = helpdesk(name="warehouse", type="sql", secrets={"url": "T_DB"},
                 settings={"query": "select case_no, verdict from results where at >= :since"},
                 mapping=helpdesk().mapping.model_copy(
                     update={"external_id": "case_no", "value": "verdict", "note": None}))  # fmt: skip
    sync.save(desk.p, c, "Ana")
    assert sync.sync(desk.p, "warehouse")["counts"]["matched"] == 5


def test_traces_from_other_tools_become_replayable(world, monkeypatch):
    monkeypatch.setenv("T_KEY", "k")
    t = make_ticket(2)
    calls = world.record(t, frozenset())
    runs = [{"trace_id": "tr", "start_time": f"2026-12-01T00:00:{i:02d}", "inputs": c["request"], "outputs": c["response"]}
            for i, c in enumerate(calls)]  # fmt: skip
    runs = [{"trace_id": "other", "inputs": {"text": "an embedding"}, "outputs": {}}, *reversed(runs)]
    c = Connection(
        name="old-traces", type="langsmith", use="traces", settings={"project_id": "p"}, secrets={"key": "T_KEY"}
    )
    sync.save(world.p, c, "Ana")
    state = sync.sync(world.p, "old-traces", Service([J({"runs": runs})]).client())
    assert state["counts"]["matched"] == 1 and state["counts"]["skipped"] == 1
    [row] = world.rows(task)
    assert row["external_id"] == t["ticket_id"] and row["has_input"]
    assert len(world.adapter.load_task(row["task_id"]).recorded) == len(t["calls"])
    assert sync.sync(world.p, "old-traces", Service([J({"runs": runs})]).client())["counts"]["known"] == 1


def test_langchain_messages_are_understood():
    call = sync.as_call(
        {"messages": [[{"id": ["langchain", "schema", "messages", "HumanMessage"], "kwargs": {"content": "hi"}}]]},
        {"generations": [[{"message": {"id": ["x", "AIMessage"], "kwargs": {
            "content": "", "tool_calls": [{"id": "1", "name": "look", "args": {"a": 1}}]}}}]]})  # fmt: skip
    assert call["request"]["messages"] == [{"role": "user", "content": "hi"}]
    f = call["response"]["choices"][0]["message"]["tool_calls"][0]["function"]
    assert f == {"name": "look", "arguments": '{"a": 1}'}


def test_a_policy_document_feeds_the_rulebook(world, monkeypatch):
    monkeypatch.setenv("T_TOKEN", "k")
    monkeypatch.setenv("T_EMAIL", "e")
    c = Connection(name="handbook", type="confluence", use="documents", settings={"site": "x", "page_id": "1"},
                   secrets={"email": "T_EMAIL", "token": "T_TOKEN"})  # fmt: skip
    sync.save(world.p, c, "Ana")
    assert "Decline a & b." in sync.document(world.p, "handbook", Service(ANSWERS["confluence"]).client())


def test_alerts_go_out_to_the_tools_a_team_watches(monkeypatch):
    for k in (
        "DATADOG_API_KEY",
        "SPLUNK_HEC_TOKEN",
        "NEW_RELIC_LICENSE_KEY",
        "NEW_RELIC_ACCOUNT",
        "PAGERDUTY_ROUTING_KEY",
    ):
        monkeypatch.setenv(k, "1")
    monkeypatch.setenv("SPLUNK_HEC_URL", "https://splunk.example:8088")
    monkeypatch.setenv("ALERT_WEBHOOK", "https://hooks.example/x")
    asked = []

    def handle(r):
        asked.append((r.url.host, json.loads(r.content)))
        return httpx.Response(500 if "splunk" in r.url.host else 202)

    alerts = [Found("a", "urgent", "Success fell", "d", "do"), Found("b", "soon", "Cost rose", "d", "do")]
    http = httpx.Client(transport=httpx.MockTransport(handle))
    assert send.send("demo", alerts, {"tasks": 5.0}, http) == ["splunk"]  # and the others still got theirs
    hosts = [h for h, _ in asked]
    assert (
        hosts.count("api.datadoghq.com") == 3 and hosts.count("events.pagerduty.com") == 1 and "hooks.example" in hosts
    )

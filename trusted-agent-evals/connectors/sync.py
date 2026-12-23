"""Bring what other systems know to the right task, and keep facts and hints apart.

An outcome is a verified answer: it grades the task. A signal is a hint, such as a reopened ticket or an error in a
log: it never grades anything, but it puts the task on the list of those a person should look at, and tells the
drafter of a rubric where the trouble was.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
import sqlalchemy as sa
from pydantic import Field

from connectors.catalog import SPECS
from connectors.engine import Session, get
from core.config import Strict
from core.platform import Platform
from core.store import Refused, now, outcome, setting, signal, task
from replay.capture import add_outcomes, import_tasks
from sdk.redact import Redactor

FIRST_DAYS, OVERLAP = 30, timedelta(hours=2)
SQL = "sql"


class Mapping(Strict):
    """Where to find things in a row. Paths look like a.b, a.0.b or fields[id=12].value."""

    external_id: str = "external_id"
    at: str | None = None
    value: str | None = None  # what the row says: the decision, or the signal
    values: dict[str, str] = {}  # for outcomes: the other system's word -> this agent's decision; the rest is skipped
    only: list[str] = []  # for signals: keep only these; empty keeps all
    verified_by: str | None = None
    note: str | None = None


class Connection(Strict):
    name: str = Field(pattern=r"[a-z0-9][a-z0-9_-]{0,40}$")
    type: str
    use: Literal["outcomes", "signals", "documents", "traces"]
    settings: dict[str, str] = {}
    secrets: dict[str, str] = {}  # name of the secret -> environment variable that holds it
    mapping: Mapping = Mapping()


def _key(p: Platform, name: str) -> str:
    return f"connection:{p.adapter.name}:{name}"


def save(p: Platform, c: Connection, by: str) -> None:
    if c.type == SQL:
        if c.use == "documents" or not c.settings.get("query", "").lstrip().lower().startswith(("select", "with")):
            raise Refused("a database connection needs a query that starts with SELECT or WITH")
        if not c.secrets.get("url"):
            raise Refused("name the environment variable that holds the database's address")
    elif c.type not in SPECS:
        raise Refused(f"there is no connector called {c.type!r}")
    elif c.use not in SPECS[c.type].gives:
        raise Refused(f"{SPECS[c.type].title} can be used for {' or '.join(SPECS[c.type].gives)}")
    for v in c.secrets.values():
        if not v.replace("_", "").isalnum() or not v.isupper():
            raise Refused("give the name of an environment variable, in capitals, and never the secret itself")
        if v in ("DATA_KEY", "GATEWAY_TOKEN", "DATABASE_URL"):
            raise Refused(f"{v} belongs to this platform and is never sent anywhere")
    wrong = set(c.mapping.values.values()) - set(p.adapter.domain.decisions)
    if wrong:
        raise Refused(f"this agent can't decide {', '.join(sorted(wrong))}")
    if c.use == "outcomes" and not c.mapping.values:
        raise Refused("say which of its values mean which decision")
    old = p.store.one(sa.select(setting.c.value).where(setting.c.key == _key(p, c.name)))
    state = old["value"]["state"] if old else {}
    p.store.write(setting.delete().where(setting.c.key == _key(p, c.name)), setting.insert().values(
        key=_key(p, c.name), value={"connection": c.model_dump(), "state": state}, by=by, at=now()))  # fmt: skip


def remove(p: Platform, name: str) -> None:
    p.store.write(setting.delete().where(setting.c.key == _key(p, name)))


def listing(p: Platform) -> list[dict[str, Any]]:
    rows = p.store.rows(sa.select(setting).where(setting.c.key.like(_key(p, "%"))).order_by(setting.c.key))
    return [r["value"] | {"by": r["by"]} for r in rows]


def load(p: Platform, name: str) -> tuple[Connection, dict[str, Any]]:
    row = p.store.one(sa.select(setting.c.value).where(setting.c.key == _key(p, name)))
    if row is None:
        raise Refused(f"there is no connection called {name!r}")
    return Connection.model_validate(row["value"]["connection"]), row["value"]["state"]


# -- reading -------------------------------------------------------------------------------


def rows(c: Connection, since: datetime, http: httpx.Client | None = None):
    if c.type == SQL:
        yield from _sql(c, since)
    else:
        yield from Session(SPECS[c.type], c.settings, c.secrets, http).pull(since)


def _sql(c: Connection, since: datetime):
    """Postgres, Redshift, MySQL, Snowflake, BigQuery, Databricks: whatever SQLAlchemy has a driver for."""
    url = os.environ.get(c.secrets["url"], "")
    if not url:
        raise Refused(f"the environment variable {c.secrets['url']} is not set")
    try:
        engine = sa.create_engine(url)
    except (sa.exc.ArgumentError, sa.exc.NoSuchModuleError, ImportError) as e:
        raise Refused("that database address is not usable; is its driver installed?") from e
    query = sa.text(c.settings["query"])
    given = {"since": since} if ":since" in c.settings["query"] else {}
    try:
        with engine.connect() as db:
            if engine.dialect.name == "postgresql":
                db.execute(sa.text("SET TRANSACTION READ ONLY"))  # elsewhere, use an account that may only read
            for r in db.execution_options(stream_results=True).execute(query, given).mappings():
                yield dict(r)
            db.rollback()
    except sa.exc.SQLAlchemyError as e:
        raise Refused(f"the database refused the query ({type(e).__name__})") from e
    finally:
        engine.dispose()


def preview(p: Platform, c: Connection, http: httpx.Client | None = None) -> dict[str, Any]:
    """Try a connection without keeping anything. Shows names and types of fields, never what is in them."""
    found, fields, matched, values = 0, {}, 0, set()
    for r in rows(c, now() - timedelta(days=FIRST_DAYS), http):
        found += 1
        _names(r, "", fields)
        ext = get(r, c.mapping.external_id)
        if ext and p.store.one(_task(p, str(ext))):
            matched += 1
            if c.mapping.value and isinstance(v := get(r, c.mapping.value), str | int | bool) and len(str(v)) <= 40:
                values.add(str(v))
        if found >= 200:
            break
    redact = Redactor(p.store.cipher, p.adapter.personal_fields).record
    return {
        "rows": found,
        "matched": matched,
        "fields": fields,
        "values": sorted(redact({"v": v})["v"] for v in values)[:30],
    }


def _names(x: Any, path: str, out: dict[str, str]) -> None:
    if isinstance(x, dict):
        for k, v in x.items():
            _names(v, f"{path}.{k}" if path else str(k), out)
    elif isinstance(x, list) and x and isinstance(x[0], dict) and path.count(".") < 4:
        _names(x[0], f"{path}.0", out)
    elif len(out) < 200:
        out.setdefault(path, type(x).__name__)


def _task(p: Platform, external_id: str):
    return sa.select(task.c.task_id).where(task.c.external_id == external_id, task.c.domain == p.adapter.name)


# -- keeping -------------------------------------------------------------------------------


def sync(p: Platform, name: str, http: httpx.Client | None = None) -> dict[str, Any]:
    c, state = load(p, name)
    if c.use == "documents":
        raise Refused("a policy is read when you draft a rulebook from it")
    begun = now()
    since = datetime.fromisoformat(state["from"]) - OVERLAP if state.get("from") else begun - timedelta(days=FIRST_DAYS)
    try:
        counts = {"outcomes": _outcomes, "signals": _signals, "traces": _traces}[c.use](p, c, rows(c, since, http))
        state = {"from": begun.isoformat(), "last": begun.isoformat(), "counts": counts, "error": None}
    except Refused as e:
        state = {**state, "last": begun.isoformat(), "error": str(e)}
    except (KeyError, TypeError, ValueError, httpx.HTTPError) as e:  # from the next run on it starts at the same point
        state = {
            **state,
            "last": begun.isoformat(),
            "error": f"its answer was not in the expected form ({type(e).__name__})",
        }
    with p.store.engine.begin() as db:
        db.execute(setting.update().where(setting.c.key == _key(p, name)).values(
            value={"connection": c.model_dump(), "state": state}))  # fmt: skip
    return state


def sync_all(p: Platform) -> None:
    for c in listing(p):
        if c["connection"]["use"] != "documents":
            sync(p, c["connection"]["name"])


def _outcomes(p: Platform, c: Connection, found) -> dict[str, int]:
    counts = {"rows": 0, "matched": 0, "unmatched": 0, "skipped": 0, "kept": 0}
    source, m = f"connector:{c.name}", c.mapping
    for r in found:
        counts["rows"] += 1
        ext, value = get(r, m.external_id), get(r, m.value or "")
        decision = m.values.get(str(value))
        if not ext or decision is None:
            counts["skipped"] += 1
            continue
        old = p.store.one(sa.select(outcome.c.source).where(outcome.c.task_id.in_(_task(p, str(ext)))))
        if old and old["source"] != source:  # what a person or another system verified is not overwritten
            counts["kept"] += 1
            continue
        note = get(r, m.note) if m.note else None
        who = get(r, m.verified_by) if m.verified_by else None
        done = add_outcomes(p.store, p.adapter, [{
            "external_id": str(ext), "label": {p.adapter.domain.decision: decision}, "note": str(note) if note else None,
            "verified_by": f"{who} in {c.name}" if who else c.name}], source)  # fmt: skip
        counts["matched"] += done["matched"]
        counts["unmatched"] += done["unmatched"]
    return counts


def _signals(p: Platform, c: Connection, found) -> dict[str, int]:
    counts = {"rows": 0, "matched": 0, "unmatched": 0, "skipped": 0, "known": 0}
    m = c.mapping
    for r in found:
        counts["rows"] += 1
        ext, value = get(r, m.external_id), get(r, m.value or "")
        if not ext or value is None or (m.only and str(value) not in m.only):
            counts["skipped"] += 1
            continue
        counts[add_signal(p, str(ext), c.name, str(value), when(get(r, m.at) if m.at else None))] += 1
    return counts


def add_signal(p: Platform, external_id: str, source: str, value: str, at: datetime | None) -> str:
    """matched | unmatched | known"""
    ids = [r["task_id"] for r in p.store.rows(_task(p, external_id))]
    if not ids:
        return "unmatched"
    at = at or now()
    text = Redactor(p.store.cipher, p.adapter.personal_fields).record({"v": value[:500]})["v"]
    new = False
    for t in ids:
        print_ = p.store.cipher.mac(f"signal:{t}:{source}:{value}:{at.isoformat()}")
        if not p.store.one(sa.select(signal.c.id).where(signal.c.print == print_)):
            new = True
            p.store.write(
                signal.insert().values(task_id=t, source=source, value=p.store.cipher.seal(text), at=at, print=print_)
            )
    return "matched" if new else "known"


def when(value: Any) -> datetime | None:
    """Times come as ISO text, or as seconds, milliseconds or nanoseconds since 1970."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        n = float(value)
        while abs(n) > 1e11:
            n /= 1000
        return datetime.fromtimestamp(n, UTC)
    except (TypeError, ValueError):
        pass
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00").replace("+0000", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=UTC)
    except ValueError:
        return None


def _traces(p: Platform, c: Connection, found) -> dict[str, int]:
    """Model calls that another tool recorded, put back together as tasks that can be replayed."""
    f = SPECS[c.type].fields if c.type in SPECS else {}
    tasks: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    counts = {"rows": 0, "matched": 0, "skipped": 0, "known": 0}
    for r in found:
        counts["rows"] += 1
        call = as_call(get(r, f["request"]), get(r, f["response"]))
        if call is None or not get(r, f["task"]):
            counts["skipped"] += 1
            continue
        tasks.setdefault(str(get(r, f["task"])), []).append((str(get(r, f["at"]) or ""), call))
    for name, calls in tasks.items():
        calls.sort(key=lambda x: x[0])
        task_id = p.store.cipher.mac(f"trace:{c.name}:{name}")[:32]
        if p.store.one(sa.select(task.c.task_id).where(task.c.task_id == task_id)):
            counts["known"] += 1
            continue
        at = when(calls[0][0])
        import_tasks(p.store, p.adapter, [{"task_id": task_id, "calls": [x for _, x in calls],
                                           "captured_at": at.isoformat() if at else None}], c.name)  # fmt: skip
        counts["matched"] += 1
    return counts


def as_call(request: Any, response: Any) -> dict[str, Any] | None:
    """OpenAI's shape, however the tool wrapped it. None if it isn't a chat call."""
    request, response = (_open(x) for x in (request, response))
    if isinstance(request, list):
        request = {"messages": request}
    if not isinstance(request, dict) or not isinstance(request.get("messages"), list):
        return None
    messages = request["messages"]
    if len(messages) == 1 and isinstance(messages[0], list):  # LangChain logs a batch of one
        messages = messages[0]
    messages = [_message(m) for m in messages]
    if isinstance(response, dict):
        if isinstance(response.get("choices"), list) and response["choices"]:
            response = response["choices"][0].get("message")
        elif response.get("generations"):
            response = get(response, "generations.0.0.message") or get(response, "generations.0.message")
        elif isinstance(response.get("messages"), list) and response["messages"]:
            response = response["messages"][-1]
    elif isinstance(response, list) and response:
        response = response[-1]
    elif isinstance(response, str):
        response = {"role": "assistant", "content": response}
    answer = _message(response)
    if not messages or None in messages or answer is None or answer["role"] != "assistant":
        return None
    keep = {k: request[k] for k in ("model", "tools") if request.get(k)}
    return {"request": {**keep, "messages": messages}, "response": {"choices": [{"message": answer}]}}


def _open(x: Any) -> Any:
    if isinstance(x, str) and x[:1] in "{[":
        try:
            return json.loads(x)
        except ValueError:
            return x
    return x


ROLES = {"human": "user", "ai": "assistant", "HumanMessage": "user", "AIMessage": "assistant", "SystemMessage": "system",
         "ToolMessage": "tool"}  # fmt: skip


def _message(m: Any) -> dict[str, Any] | None:
    if not isinstance(m, dict):
        return None
    if isinstance(m.get("id"), list) and isinstance(m.get("kwargs"), dict):  # LangChain's serialised form
        m = {"role": ROLES.get(m["id"][-1], m["id"][-1]), **m["kwargs"]}
    role = m.get("role") or m.get("type")
    out: dict[str, Any] = {"role": ROLES.get(role, role), "content": m.get("content")}
    if out["role"] not in ("system", "developer", "user", "assistant", "tool"):
        return None
    if m.get("tool_call_id"):
        out["tool_call_id"] = m["tool_call_id"]
    calls = m.get("tool_calls") or (m.get("additional_kwargs") or {}).get("tool_calls")
    if calls:
        out["tool_calls"] = [c if "function" in c else {"id": c["id"], "type": "function", "function": {
            "name": c["name"], "arguments": json.dumps(c.get("args") or {})}} for c in calls]  # fmt: skip
    return out


def document(p: Platform, name: str, http: httpx.Client | None = None) -> str:
    c, _ = load(p, name)
    if c.use != "documents":
        raise Refused("this connection does not hold a policy")
    text = "\n".join(r.get("text", "") for r in rows(c, now(), http)).strip()
    if not text:
        raise Refused("that document has no text")
    return text


# -- what people should look at ------------------------------------------------------------


def signals_of(p: Platform, task_ids: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for r in p.store.rows(sa.select(signal).where(signal.c.task_id.in_(task_ids)).order_by(signal.c.at)):
        out.setdefault(r["task_id"], []).append(f"{r['source']}: {p.store.cipher.open(r['value'])}")
    return out


def to_look_at(p: Platform, limit: int = 50) -> list[dict[str, Any]]:
    """Tasks with hints but no verified outcome."""
    from core.store import run

    q = (sa.select(task.c.task_id, task.c.external_id, sa.func.count(signal.c.id).label("n"), sa.func.max(signal.c.at).label("at"))
         .join(signal, signal.c.task_id == task.c.task_id).outerjoin(outcome, outcome.c.task_id == task.c.task_id)
         .where(task.c.domain == p.adapter.name, outcome.c.task_id.is_(None))
         .group_by(task.c.task_id, task.c.external_id).order_by(sa.desc("n"), sa.desc("at")).limit(limit))  # fmt: skip
    found = p.store.rows(q)
    said = signals_of(p, [r["task_id"] for r in found])
    runs = {r["task_id"]: r for r in p.store.rows(sa.select(run.c.task_id, run.c.run_id, run.c.decision).where(
        run.c.kind == "live", run.c.task_id.in_([r["task_id"] for r in found])))}  # fmt: skip
    return [{"task_id": r["task_id"], "task": r["external_id"], "signals": said[r["task_id"]],
             "run_id": runs.get(r["task_id"], {}).get("run_id"), "decision": runs.get(r["task_id"], {}).get("decision")}
            for r in found]  # fmt: skip


def settle(p: Platform, task_id: str, decision: str, by: str, note: str | None = None) -> None:
    """A person turns a hint into a verified outcome."""
    if decision not in p.adapter.domain.decisions:
        raise Refused(f"{decision!r} is not a decision that this agent can take")
    add_outcomes(p.store, p.adapter, [{"task_id": task_id, "label": {p.adapter.domain.decision: decision},
                                       "verified_by": by, "note": note}], "console")  # fmt: skip

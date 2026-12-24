"""A made-up helpdesk with a database of its own. The demo reads it through the same SQL connector that customers use."""

from __future__ import annotations

import os
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import sqlalchemy as sa

from connectors import sync as connectors
from connectors.sync import Connection, Mapping
from core.platform import Platform
from core.store import now

md = sa.MetaData()
closed = sa.Table("closed_cases", md, sa.Column("case_number", sa.String, primary_key=True), sa.Column("result", sa.String),
                  sa.Column("checked_by", sa.String), sa.Column("checked_at", sa.DateTime))  # fmt: skip
events = sa.Table("case_events", md, sa.Column("case_number", sa.String), sa.Column("event", sa.String),
                  sa.Column("at", sa.DateTime))  # fmt: skip
SAID = ("reopened by the customer", "customer replied: this is not what was agreed", "rated 1 out of 5")
SECRET = "HELPDESK_DB_URL"


def open_desk(folder: Path) -> sa.Engine:
    """Readable by the connector from now on, because the address is in the environment."""
    os.environ[SECRET] = f"sqlite:///{(folder / 'helpdesk.db').resolve()}"
    engine = sa.create_engine(os.environ[SECRET])
    md.create_all(engine)
    return engine


def close_cases(desk: sa.Engine, rows: Iterable[dict[str, Any]], decision: str) -> None:
    at = (now() - timedelta(days=1)).replace(tzinfo=None)
    new = [{"case_number": r["external_id"], "result": r["label"][decision], "checked_by": "quality team", "checked_at": at}
           for r in rows]  # fmt: skip
    if new:
        with desk.begin() as c:
            c.execute(closed.insert().prefix_with("OR REPLACE"), new)


def complain(desk: sa.Engine, cases: list[str]) -> None:
    """Some customers come back before anybody has checked the case."""
    at: datetime = (now() - timedelta(hours=5)).replace(tzinfo=None)
    with desk.begin() as c:
        c.execute(events.insert(), [{"case_number": x, "event": SAID[i % len(SAID)], "at": at - timedelta(minutes=37 * i)}
                                    for i, x in enumerate(cases)])  # fmt: skip


def connect(p: Platform) -> None:
    """Save both connections once, and read them."""
    known = {c["connection"]["name"] for c in connectors.listing(p)}
    for c in (
        Connection(name="helpdesk", type="sql", use="outcomes", secrets={"url": SECRET},
                   settings={"query": "select * from closed_cases where checked_at >= :since"},
                   mapping=Mapping(external_id="case_number", value="result", at="checked_at", verified_by="checked_by",
                                   values={d: d for d in p.adapter.domain.decisions})),
        Connection(name="helpdesk-events", type="sql", use="signals", secrets={"url": SECRET},
                   settings={"query": "select * from case_events where at >= :since"},
                   mapping=Mapping(external_id="case_number", value="event", at="at")),
    ):  # fmt: skip
        if c.name not in known:
            connectors.save(p, c, "simulated approver")
        connectors.sync(p, c.name)

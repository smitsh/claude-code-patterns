"""One engine for every connector: signing in, asking, paging, waiting when told to, and never leaving the host.

A service is described by a Spec in catalog.py. Secrets come from environment variables, which are named in the
connection but never stored with it.
"""

from __future__ import annotations

import base64
import csv
import gzip
import io
import json
import logging
import os
import re
import time
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from core.store import Refused

log = logging.getLogger("connectors")
MAX_PAGES, MAX_WAIT_S, TRIES = 500, 60.0, 5
SAFE = re.compile(r"[A-Za-z0-9._~-]+")


@dataclass(frozen=True)
class Spec:
    name: str
    title: str
    group: str
    gives: tuple[str, ...]  # outcomes | signals | documents | traces
    url: str = ""  # with {settings}; what a setting may hold is limited to safe characters
    settings: tuple[str, ...] = ()
    free: tuple[str, ...] = ()  # settings that go into the request body or query, such as a search
    secrets: tuple[str, ...] = ()
    auth: str = "none"  # none | bearer | basic | headers | login
    headers: dict[str, str] = field(default_factory=dict)  # may use {secrets}
    login: Callable[[Session], dict[str, str]] | None = None
    method: str = "GET"
    params: Callable[[Session, datetime], dict[str, Any]] | None = None
    body: Callable[[Session, datetime], Any] | None = None
    form: bool = False
    items: str = ""  # path of the list in the answer; empty means the answer itself
    parse: Callable[[httpx.Response], list[Any]] | None = None
    after: Callable[[httpx.Response, Any, list[Any], dict[str, Any], Any], Any] | None = None  # see _pages
    rows: Callable[[Session, datetime], Iterator[dict[str, Any]]] | None = None  # for services that need several steps
    fields: dict[str, str] = field(default_factory=dict)  # usual mapping: external_id, at, value
    note: str = ""


class Session:
    """One connection to one service."""

    def __init__(self, spec: Spec, settings: dict[str, str], secrets: dict[str, str], http: httpx.Client | None = None):
        missing = [k for k in (*spec.settings, *spec.free) if not settings.get(k)]
        if missing:
            raise Refused(f"{spec.title} needs {', '.join(missing)}")
        for k in spec.settings:
            ok = _good_base(settings[k]) if k == "base_url" else SAFE.fullmatch(settings[k]) and settings[k].strip(".")
            if not ok:
                raise Refused(f"{k} has characters that do not belong there, or is not an https address")
        self.spec, self.settings, self.sleep = spec, settings, time.sleep
        self.secret = {}
        for k in spec.secrets:
            variable = secrets.get(k) or ""
            self.secret[k] = os.environ.get(variable, "")
            if not self.secret[k]:
                raise Refused(f"{k}: the environment variable {variable or '(not named)'} is not set")
        self.http = http or httpx.Client(timeout=60, follow_redirects=False)
        self.headers = {k: v.format(**self.secret) for k, v in spec.headers.items()}
        if spec.auth == "bearer":
            self.headers["authorization"] = f"Bearer {self.secret[spec.secrets[0]]}"
        elif spec.auth == "basic":
            pair = ":".join([*self.secret.values(), ""][:2])
            self.headers["authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
        self.url = spec.url.format(**settings) if spec.url else ""
        if spec.login:
            self.headers |= spec.login(self)

    def ask(self, method: str, url: str, **kw: Any) -> httpx.Response:
        """One request, repeated while the service is busy. Secrets go to the service's own host only."""
        if self.url and urlsplit(url)[:2] != urlsplit(self.url)[:2] and not kw.pop("elsewhere", False):
            raise Refused(f"{self.spec.title} sent a link to another address, which was not followed")
        kw.pop("elsewhere", None)
        headers = self.headers | kw.pop("headers", {})
        for i in range(TRIES):
            try:
                r = self.http.request(method, url, headers=headers, **kw)
            except httpx.HTTPError as e:
                if i + 1 == TRIES:
                    raise Refused(f"{self.spec.title} could not be reached ({type(e).__name__})") from e
                self.sleep(2**i)
                continue
            if r.status_code != 429 and r.status_code < 500:
                break
            wait = r.headers.get("retry-after", "")
            self.sleep(min(MAX_WAIT_S, float(wait) if wait.isdigit() else 2**i))
        if r.status_code >= 300:  # the answer may repeat what was asked, so only its code is shown
            hint = {401: "the credentials were refused", 403: "this account may not read it", 404: "not found"}
            raise Refused(
                f"{self.spec.title} answered {r.status_code}: {hint.get(r.status_code, 'see its status page')}"
            )
        return r

    def pull(self, since: datetime) -> Iterator[dict[str, Any]]:
        if self.spec.rows:
            yield from self.spec.rows(self, since)
            return
        for page in self._pages(since):
            for x in page:
                if isinstance(x, dict):
                    yield x

    def _pages(self, since: datetime) -> Iterator[list[Any]]:
        """`after` gets (response, data, items, params, body) and returns what to ask next: a link, or changes to
        the params or body as {"params": …} or {"body": …}. None ends it."""
        s = self.spec
        url, params, body = self.url, s.params(self, since) if s.params else {}, s.body(self, since) if s.body else None
        for _ in range(MAX_PAGES):
            sent = {"data" if s.form else "json": body} if body is not None else {}
            r = self.ask(s.method, url, params=params or None, **sent)
            data = None if s.parse else r.json()
            items = s.parse(r) if s.parse else get(data, s.items) if s.items else data
            items = items if isinstance(items, list) else []
            yield items
            more = s.after(r, data, items, params, body) if s.after else None
            if not more:
                return
            if isinstance(more, str):
                url, params = urljoin(url, more), {}
            else:
                params, body = more.get("params", params), more.get("body", body)
        raise Refused(f"{s.title} has more than {MAX_PAGES} pages; choose a later start or a narrower search")


def _good_base(url: str) -> bool:
    u = urlsplit(url)
    local = u.hostname in ("localhost", "127.0.0.1")
    return (
        bool(u.hostname) and not u.username and not u.query and (u.scheme == "https" or (u.scheme == "http" and local))
    )


def get(obj: Any, path: str) -> Any:
    """Read 'a.b', 'a.0.b', or 'fields[id=12].value' for a list of named fields. None if it isn't there."""
    for part in re.findall(r"[^.\[\]]+=[^\]]+(?=\])|[^.\[\]]+", path):
        if isinstance(obj, list) and "=" in part:
            key, value = part.split("=", 1)
            obj = next((x for x in obj if isinstance(x, dict) and str(x.get(key)) == value), None)
        elif isinstance(obj, list) and part.isdigit():
            obj = obj[int(part)] if int(part) < len(obj) else None
        elif isinstance(obj, dict):
            obj = obj.get(part)
        else:
            return None
    return obj


# -- shapes that answers come in -----------------------------------------------------------


def jsonl(text: str) -> list[Any]:
    return [json.loads(x) for x in text.splitlines() if x.strip()]


def csv_rows(text: str) -> list[dict[str, Any]]:
    return list(csv.DictReader(io.StringIO(text.removeprefix("\ufeff"))))


def zipped(data: bytes, limit: int = 1 << 30) -> Iterator[str]:
    """Text files in a zip, each perhaps also gzipped, without letting a small file unpack into a huge one."""
    left = limit
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            with z.open(info) as f:
                stream = gzip.GzipFile(fileobj=f) if info.filename.endswith(".gz") else f
                raw = stream.read(left + 1)
            left -= len(raw)
            if left < 0:
                raise Refused("the export is too large; choose a later start")
            yield raw.decode("utf-8", "replace")

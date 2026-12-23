"""The services that show how a case really turned out, each as a short description for engine.py.

These follow the services' public APIs as known when written, and are tested against simulated versions of them. None
has been run against a real account yet: the first connection to each one is that test.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from html import unescape
from typing import Any

from connectors.engine import Session, Spec, csv_rows, get, jsonl, zipped
from core.store import Refused, now

SUPPORT, DATA, BEHAVIOUR, MONITORING = "Support and CRM", "Data and BI", "Product behaviour", "Monitoring and incidents"
TRACES, QUALITY, POLICY = "Agent traces", "Payments and quality", "Policies"
FACTS, HINTS = ("outcomes", "signals"), ("signals",)


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ms(t: datetime) -> int:
    return int(t.timestamp() * 1000)


def _body_cursor(path: str, put: str):
    """The answer names a cursor; the next question carries it at `put` in the body."""

    def after(r, data, items, params, body):
        cursor = get(data, path)
        if not cursor:
            return None
        out = json.loads(json.dumps(body))
        *way, last = put.split(".")
        spot = out
        for k in way:
            spot = spot.setdefault(k, {})
        spot[last] = cursor
        return {"body": out}

    return after


def _param_cursor(path: str, name: str):
    return lambda r, data, items, params, body: (
        {"params": params | {name: get(data, path)}} if get(data, path) else None
    )


def _offset(name: str, size: int):
    def after(r, data, items, params, body):
        return {"params": params | {name: int(params.get(name) or 0) + len(items)}} if len(items) >= size else None

    return after


def _link(path: str):
    return lambda r, data, items, params, body: get(data, path)


def _link_header(r, data, items, params, body):
    for part in r.headers.get("link", "").split(","):
        if 'rel="next"' in part and 'results="false"' not in part:
            return part[part.index("<") + 1 : part.index(">")]
    return None


# -- services that need more than one kind of question --------------------------------------


def _looker_login(s: Session) -> dict[str, str]:
    r = s.ask("POST", f"{s.settings['base_url']}/api/4.0/login",
              data={"client_id": s.secret["client_id"], "client_secret": s.secret["client_secret"]})  # fmt: skip
    return {"authorization": f"token {r.json()['access_token']}"}


def _tableau_login(s: Session) -> dict[str, str]:
    r = s.ask("POST", f"{s.settings['base_url']}/api/3.22/auth/signin", headers={"accept": "application/json"}, json={
        "credentials": {"personalAccessTokenName": s.secret["token_name"], "personalAccessTokenSecret": s.secret["token"],
                        "site": {"contentUrl": s.settings["site"]}}})  # fmt: skip
    c = r.json()["credentials"]
    s.url = s.url.replace("SITE_ID", c["site"]["id"])
    return {"x-tableau-auth": c["token"]}


def _microsoft_login(scope: str):
    def login(s: Session) -> dict[str, str]:
        r = s.ask("POST", f"https://login.microsoftonline.com/{s.settings['tenant']}/oauth2/v2.0/token", elsewhere=True, data={
            "grant_type": "client_credentials", "client_id": s.secret["client_id"], "client_secret": s.secret["client_secret"],
            "scope": scope})  # fmt: skip
        return {"authorization": f"Bearer {r.json()['access_token']}"}

    return login


def _amplitude(s: Session, since: datetime) -> Iterator[dict[str, Any]]:
    start = since
    while start < now():
        end = min(start + timedelta(days=1), now())
        r = s.ask("GET", s.url, params={"start": start.strftime("%Y%m%dT%H"), "end": end.strftime("%Y%m%dT%H")})
        for text in zipped(r.content):
            yield from jsonl(text)
        start = end + timedelta(hours=1)


def _qualtrics(s: Session, since: datetime) -> Iterator[dict[str, Any]]:
    job = s.ask("POST", s.url, json={"format": "json", "startDate": _iso(since)}).json()["result"]["progressId"]
    for _ in range(120):
        p = s.ask("GET", f"{s.url}/{job}").json()["result"]
        if p["status"] == "failed":
            raise Refused("Qualtrics could not make the export")
        if p.get("fileId"):
            for text in zipped(s.ask("GET", f"{s.url}/{p['fileId']}/file").content):
                yield from json.loads(text)["responses"]
            return
        s.sleep(2)
    raise Refused("Qualtrics took too long to make the export")


def _loki(r) -> list[dict[str, Any]]:
    out = []
    for stream in r.json()["data"]["result"]:
        for at, line in stream["values"]:
            try:
                said = json.loads(line)
            except ValueError:
                said = None
            out.append({"labels": stream["stream"], "line": said if isinstance(said, dict) else {"text": line},
                        "at": datetime.fromtimestamp(int(at) / 1e9, UTC).isoformat()})  # fmt: skip
    return out


def _stripe_after(r, data, items, params, body):
    return {"params": params | {"starting_after": items[-1]["id"]}} if data.get("has_more") and items else None


def _zendesk_after(r, data, items, params, body):
    return None if data.get("end_of_stream") else data.get("after_url")


def _langfuse_after(r, data, items, params, body):
    return {"params": params | {"page": params["page"] + 1}} if params["page"] < get(data, "meta.totalPages") else None


# -- documents -----------------------------------------------------------------------------


def plain(html: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", "", html)
    text = re.sub(r"(?i)<(br|/p|/li|/h[1-6]|/tr|/div)[^>]*>", "\n", text)
    lines = (re.sub(r"\s+", " ", x).strip() for x in unescape(re.sub(r"<[^>]+>", " ", text)).splitlines())
    return "\n".join(x for x in lines if x)


def _notion(s: Session, since: datetime) -> Iterator[dict[str, Any]]:
    lines, params = [], {"page_size": 100}
    while True:
        data = s.ask("GET", s.url, params=params).json()
        for b in data["results"]:
            text = "".join(t.get("plain_text", "") for t in (b.get(b["type"]) or {}).get("rich_text") or [])
            if text:
                lines.append(text)
        if not data.get("has_more"):
            break
        params["start_cursor"] = data["next_cursor"]
    yield {"text": "\n".join(lines)}


def _text(r) -> list[dict[str, Any]]:
    kind = r.headers.get("content-type", "")
    if not kind.startswith("text/"):
        raise Refused("that file isn't plain text; save it as text first")
    return [{"text": plain(r.text) if "html" in kind else r.text}]


def S(name, title, group, gives, **kw) -> Spec:  # noqa: N802
    return Spec(name=name, title=title, group=group, gives=gives, **kw)


SPECS = {s.name: s for s in (
    # Support and CRM: where the verified outcome usually is
    S("zendesk", "Zendesk", SUPPORT, FACTS, url="https://{subdomain}.zendesk.com/api/v2/incremental/tickets/cursor.json",
      settings=("subdomain",), secrets=("login", "token"), auth="basic", items="tickets", after=_zendesk_after,
      params=lambda s, t: {"start_time": int(t.timestamp())},
      fields={"external_id": "external_id", "at": "updated_at", "value": "status"},
      note='login is the e-mail address followed by "/token". Custom fields: custom_fields[id=123].value'),
    S("intercom", "Intercom", SUPPORT, FACTS, url="https://api.intercom.io/conversations/search", method="POST",
      secrets=("token",), auth="bearer", headers={"intercom-version": "2.11"}, items="conversations",
      body=lambda s, t: {"query": {"field": "updated_at", "operator": ">", "value": int(t.timestamp())},
                         "pagination": {"per_page": 100}},
      after=_body_cursor("pages.next.starting_after", "pagination.starting_after"),
      fields={"external_id": "custom_attributes.case_id", "at": "updated_at", "value": "conversation_rating.rating"}),
    S("servicenow", "ServiceNow", SUPPORT, FACTS, url="https://{instance}.service-now.com/api/now/table/{table}",
      settings=("instance", "table"), secrets=("user", "password"), auth="basic", items="result",
      after=_offset("sysparm_offset", 1000),
      params=lambda s, t: {"sysparm_query": f"sys_updated_on>={t.astimezone(UTC):%Y-%m-%d %H:%M:%S}^ORDERBYsys_updated_on",
                           "sysparm_limit": 1000, "sysparm_offset": 0},
      fields={"external_id": "correlation_id", "at": "sys_updated_on", "value": "close_code"}),
    S("salesforce", "Salesforce", SUPPORT, FACTS, url="https://{domain}.my.salesforce.com/services/data/v61.0/query",
      settings=("domain",), free=("soql",), secrets=("token",), auth="bearer", items="records", after=_link("nextRecordsUrl"),
      params=lambda s, t: {"q": s.settings["soql"].replace(":since", _iso(t))},
      fields={"external_id": "CaseNumber", "at": "LastModifiedDate", "value": "Status"},
      note="For example: SELECT CaseNumber, Status, LastModifiedDate FROM Case WHERE LastModifiedDate >= :since"),
    S("hubspot", "HubSpot", SUPPORT, FACTS, url="https://api.hubapi.com/crm/v3/objects/{object}/search", method="POST",
      settings=("object",), free=("properties",), secrets=("token",), auth="bearer", items="results",
      body=lambda s, t: {"limit": 100, "properties": [x.strip() for x in s.settings["properties"].split(",")], "filterGroups": [
          {"filters": [{"propertyName": "hs_lastmodifieddate", "operator": "GTE", "value": str(_ms(t))}]}]},
      after=_body_cursor("paging.next.after", "after"),
      fields={"external_id": "properties.case_id", "at": "updatedAt", "value": "properties.hs_pipeline_stage"}),
    S("freshdesk", "Freshdesk", SUPPORT, FACTS, url="https://{domain}.freshdesk.com/api/v2/tickets", settings=("domain",),
      secrets=("key",), auth="basic", params=lambda s, t: {"updated_since": _iso(t), "per_page": 100}, after=_link_header,
      fields={"external_id": "custom_fields.cf_case_id", "at": "updated_at", "value": "status"}),
    S("jira", "Jira", SUPPORT, FACTS, url="https://{site}.atlassian.net/rest/api/3/search/jql", settings=("site",), free=("jql",),
      secrets=("email", "token"), auth="basic", items="issues", after=_param_cursor("nextPageToken", "nextPageToken"),
      params=lambda s, t: {"jql": s.settings["jql"].replace(":since", f'"{t.astimezone(UTC):%Y-%m-%d %H:%M}"'), "maxResults": 100,
                           "fields": "*all"},
      fields={"external_id": "fields.customfield_10000", "at": "fields.updated", "value": "fields.resolution.name"},
      note="For example: project = QA AND updated >= :since"),
    # Data and BI: for a database use the "sql" connector
    S("looker", "Looker", DATA, FACTS, url="{base_url}/api/4.0/looks/{look_id}/run/json", settings=("base_url", "look_id"),
      secrets=("client_id", "client_secret"), auth="login", login=_looker_login,
      note="Runs a saved Look; its column names are the fields. Let the Look itself cover the recent days."),
    S("tableau", "Tableau", DATA, FACTS, url="{base_url}/api/3.22/sites/SITE_ID/views/{view_id}/data",
      settings=("base_url", "site", "view_id"), secrets=("token_name", "token"), auth="login", login=_tableau_login,
      parse=lambda r: csv_rows(r.text)),
    S("powerbi", "Power BI", DATA, FACTS, url="https://api.powerbi.com/v1.0/myorg/datasets/{dataset}/executeQueries", method="POST",
      settings=("tenant", "dataset"), free=("dax",), secrets=("client_id", "client_secret"), auth="login",
      login=_microsoft_login("https://analysis.windows.net/powerbi/api/.default"), items="results.0.tables.0.rows",
      body=lambda s, t: {"queries": [{"query": s.settings["dax"]}], "serializerSettings": {"includeNulls": True}}),
    S("metabase", "Metabase", DATA, FACTS, url="{base_url}/api/card/{card_id}/query/json", settings=("base_url", "card_id"),
      method="POST", secrets=("key",), auth="headers", headers={"x-api-key": "{key}"}, body=lambda s, t: {}),
    # Product behaviour: what the customer did next
    S("amplitude", "Amplitude", BEHAVIOUR, HINTS, url="https://amplitude.com/api/2/export", secrets=("key", "secret"), auth="basic",
      rows=_amplitude, fields={"external_id": "event_properties.case_id", "at": "event_time", "value": "event_type"}),
    S("mixpanel", "Mixpanel", BEHAVIOUR, HINTS, url="https://data.mixpanel.com/api/2.0/export", settings=("project_id",),
      secrets=("user", "secret"), auth="basic", parse=lambda r: jsonl(r.text),
      params=lambda s, t: {"project_id": s.settings["project_id"], "from_date": f"{t:%Y-%m-%d}", "to_date": f"{now():%Y-%m-%d}"},
      fields={"external_id": "properties.case_id", "at": "properties.time", "value": "event"}),
    S("posthog", "PostHog", BEHAVIOUR, HINTS, url="{base_url}/api/projects/{project_id}/events/", settings=("base_url", "project_id"),
      secrets=("key",), auth="bearer", items="results", after=_link("next"), params=lambda s, t: {"after": _iso(t), "limit": 100},
      fields={"external_id": "properties.case_id", "at": "timestamp", "value": "event"}),
    # Monitoring and incidents: what broke around it
    S("datadog", "Datadog", MONITORING, HINTS, url="https://api.{site}/api/v2/logs/events/search", settings=("site",), free=("query",),
      secrets=("api_key", "app_key"), auth="headers", headers={"dd-api-key": "{api_key}", "dd-application-key": "{app_key}"},
      method="POST", items="data", after=_body_cursor("meta.page.after", "page.cursor"),
      body=lambda s, t: {"filter": {"query": s.settings["query"], "from": _iso(t), "to": "now"}, "page": {"limit": 1000},
                         "sort": "timestamp"},
      fields={"external_id": "attributes.attributes.case_id", "at": "attributes.timestamp", "value": "attributes.status"}),
    S("splunk", "Splunk", MONITORING, HINTS, url="{base_url}/services/search/v2/jobs/export", settings=("base_url",), free=("search",),
      secrets=("token",), auth="bearer", method="POST", form=True,
      body=lambda s, t: {"search": s.settings["search"], "earliest_time": _iso(t), "output_mode": "json"},
      parse=lambda r: [x["result"] for x in jsonl(r.text) if x.get("result") and not x.get("preview")],
      fields={"external_id": "case_id", "at": "_time", "value": "log_level"}, note="For example: search index=main case_id=*"),
    S("newrelic", "New Relic", MONITORING, HINTS, url="https://api.newrelic.com/graphql", settings=("account",), free=("nrql",),
      secrets=("key",), auth="headers", headers={"api-key": "{key}"}, method="POST", items="data.actor.account.nrql.results",
      body=lambda s, t: {"query": "query($id: Int!, $q: Nrql!) { actor { account(id: $id) { nrql(query: $q) { results } } } }",
                         "variables": {"id": int(s.settings["account"]), "q": s.settings["nrql"].replace(":since", str(_ms(t)))}},
      fields={"external_id": "case_id", "at": "timestamp", "value": "message"},
      note="For example: SELECT * FROM TransactionError SINCE :since LIMIT MAX"),
    S("grafana", "Grafana Loki", MONITORING, HINTS, url="{base_url}/loki/api/v1/query_range", settings=("base_url",), free=("query",),
      secrets=("user", "token"), auth="basic", parse=_loki,
      params=lambda s, t: {"query": s.settings["query"], "start": _ms(t) * 1_000_000, "limit": 5000, "direction": "forward"},
      fields={"external_id": "line.case_id", "at": "at", "value": "line.level"}, note="Reads at most 5,000 lines each time."),
    S("sentry", "Sentry", MONITORING, HINTS, url="https://sentry.io/api/0/projects/{organization}/{project}/events/",
      settings=("organization", "project"), secrets=("token",), auth="bearer", after=_link_header,
      params=lambda s, t: {"start": _iso(t), "end": _iso(now()), "full": "true"},
      fields={"external_id": "tags[key=case_id].value", "at": "dateCreated", "value": "title"}),
    S("pagerduty", "PagerDuty", MONITORING, HINTS, url="https://api.pagerduty.com/incidents", secrets=("token",), auth="headers",
      headers={"authorization": "Token token={token}", "accept": "application/json"}, items="incidents", after=_offset("offset", 100),
      params=lambda s, t: {"since": _iso(t), "until": _iso(now()), "limit": 100, "offset": 0},
      fields={"external_id": "incident_key", "at": "created_at", "value": "title"}),
    # Payments and quality
    S("stripe", "Stripe", QUALITY, FACTS, url="https://api.stripe.com/v1/{object}", settings=("object",), secrets=("key",),
      auth="bearer", items="data", after=_stripe_after, params=lambda s, t: {"created[gte]": int(t.timestamp()), "limit": 100},
      fields={"external_id": "metadata.case_id", "at": "created", "value": "status"}, note="object: disputes, refunds or charges"),
    S("qualtrics", "Qualtrics", QUALITY, HINTS, url="https://{datacenter}.qualtrics.com/API/v3/surveys/{survey}/export-responses",
      settings=("datacenter", "survey"), secrets=("token",), auth="headers", headers={"x-api-token": "{token}"}, rows=_qualtrics,
      fields={"external_id": "values.case_id", "at": "values.recordedDate", "value": "values.QID1"}),
    S("gong", "Gong", QUALITY, HINTS, url="https://api.gong.io/v2/calls/extensive", secrets=("key", "secret"), auth="basic",
      method="POST", items="calls", after=_body_cursor("records.cursor", "cursor"),
      body=lambda s, t: {"filter": {"fromDateTime": _iso(t)}, "contentSelector": {"context": "Extended"}},
      fields={"external_id": "metaData.customData", "at": "metaData.started", "value": "metaData.title"}),
    # Agent traces that already exist elsewhere
    S("langsmith", "LangSmith", TRACES, ("traces",), url="https://api.smith.langchain.com/api/v1/runs/query", settings=("project_id",),
      secrets=("key",), auth="headers", headers={"x-api-key": "{key}"}, method="POST", items="runs",
      body=lambda s, t: {"session": [s.settings["project_id"]], "run_type": "llm", "start_time": _iso(t), "limit": 100},
      after=_body_cursor("cursors.next", "cursor"),
      fields={"task": "trace_id", "at": "start_time", "request": "inputs", "response": "outputs"}),
    S("langfuse", "Langfuse", TRACES, ("traces",), url="{base_url}/api/public/observations", settings=("base_url",),
      secrets=("public_key", "secret_key"), auth="basic", items="data", after=_langfuse_after,
      params=lambda s, t: {"type": "GENERATION", "fromStartTime": _iso(t), "page": 1, "limit": 100},
      fields={"task": "traceId", "at": "startTime", "request": "input", "response": "output"}),
    S("phoenix", "Arize Phoenix", TRACES, ("traces",), url="{base_url}/v1/projects/{project}/spans", settings=("base_url", "project"),
      secrets=("key",), auth="bearer", items="data", after=_param_cursor("next_cursor", "cursor"),
      params=lambda s, t: {"start_time": _iso(t), "limit": 100},
      fields={"task": "context.trace_id", "at": "start_time", "request": "attributes.input.value",
              "response": "attributes.output.value"}),
    # Policies, for the rulebook
    S("confluence", "Confluence", POLICY, ("documents",), url="https://{site}.atlassian.net/wiki/api/v2/pages/{page_id}",
      settings=("site", "page_id"), secrets=("email", "token"), auth="basic", params=lambda s, t: {"body-format": "storage"},
      parse=lambda r: [{"text": plain(r.json()["body"]["storage"]["value"])}]),
    S("notion", "Notion", POLICY, ("documents",), url="https://api.notion.com/v1/blocks/{page_id}/children", settings=("page_id",),
      secrets=("token",), auth="bearer", headers={"notion-version": "2022-06-28"}, rows=_notion),
    S("google_drive", "Google Drive", POLICY, ("documents",), url="https://www.googleapis.com/drive/v3/files/{file_id}/export",
      settings=("file_id",), secrets=("token",), auth="bearer", params=lambda s, t: {"mimeType": "text/plain"}, parse=_text),
    S("sharepoint", "SharePoint", POLICY, ("documents",),
      url="https://graph.microsoft.com/v1.0/sites/{site_id}/pages/{page_id}/microsoft.graph.sitePage/webParts",
      settings=("tenant", "site_id", "page_id"), secrets=("client_id", "client_secret"), auth="login",
      login=_microsoft_login("https://graph.microsoft.com/.default"),
      parse=lambda r: [{"text": plain("\n".join(x.get("innerHtml") or "" for x in r.json()["value"]))}]),
)}  # fmt: skip

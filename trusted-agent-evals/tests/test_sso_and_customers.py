"""Signing in through a simulated identity provider, and two customers that can't reach each other's data."""

import json
import os
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
import sqlalchemy as sa
import yaml
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from adapters.demo.data import make_ticket
from console.app import create_console
from console.sso import Sso, SsoConfig
from core.blobs import Cipher
from core.store import Refused, audit, run
from gate.customers import create
from tests.conftest import World

ISSUER = "https://login.example"


class Provider:
    """What an identity provider does, with switches to make it misbehave."""

    def __init__(self):
        self.key, self.kid = rsa.generate_private_key(65537, 2048), "k1"
        self.claims, self.asked, self.algorithm = {}, [], "RS256"

    def rotate(self):
        self.key, self.kid = rsa.generate_private_key(65537, 2048), self.kid + "x"

    def handle(self, r):
        path = r.url.path
        self.asked.append(path)
        if path.endswith("openid-configuration"):
            return httpx.Response(200, json={"issuer": ISSUER, "authorization_endpoint": ISSUER + "/auth",
                                             "token_endpoint": ISSUER + "/token", "jwks_uri": ISSUER + "/keys"})  # fmt: skip
        if path == "/keys":
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
            return httpx.Response(200, json={"keys": [jwk | {"kid": self.kid, "alg": "RS256", "use": "sig"}]})
        sent = parse_qs(r.content.decode())
        assert sent["client_secret"] == ["s3cret"] and sent["code_verifier"]
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": "console", "sub": "u1", "iat": now, "exp": now + 300, "email": "ana@example.com",
                  "groups": ["approvers"], **self.claims}  # fmt: skip
        key = self.key if self.algorithm == "RS256" else "x" * 32
        return httpx.Response(200, json={"id_token": jwt.encode(claims, key, self.algorithm, {"kid": self.kid})})


@pytest.fixture
def company(world, monkeypatch):
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "s3cret")
    world.idp = Provider()
    cfg = SsoConfig(issuer=ISSUER, client_id="console", client_secret_env="OIDC_CLIENT_SECRET",
                    redirect_uri="https://console.example/api/sso/callback",
                    roles={"approvers": "approver", "reviewers": "reviewer"})  # fmt: skip
    sso = Sso(cfg, httpx.Client(transport=httpx.MockTransport(world.idp.handle)))
    world.console = create_console(world.p, [], sso=sso)
    return world


def sign_in(company, change=lambda q: None, http=None):
    http = http or TestClient(company.console, base_url="https://console.example", follow_redirects=False)
    r = http.get("/api/sso/start")
    q = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
    company.idp.claims.setdefault("nonce", q["nonce"])
    change(q)
    r = http.get("/api/sso/callback", params={"code": "c", "state": q["state"]})
    company.idp.claims.pop("nonce", None)
    return http, r


def test_the_company_account_decides_who_may_do_what(company):
    http, r = sign_in(company)
    assert r.headers["location"] == "/" and "SameSite=strict" in r.headers["set-cookie"]
    me = http.get("/api/me").json()
    assert (me["name"], me["role"]) == ("ana@example.com", "approver")
    assert company.rows(audit)[0]["who"] == "ana@example.com"
    company.idp.claims = {"groups": ["reviewers", "approvers", "unknown"]}
    assert sign_in(company)[0].get("/api/me").json()["role"] == "approver"
    company.idp.claims = {"groups": "reviewers", "email_verified": False}
    me = sign_in(company)[0].get("/api/me").json()
    assert (me["name"], me["role"]) == ("u1", "reviewer")  # an unproven address is not a name to approve under


@pytest.mark.parametrize("claims, problem", [
    ({"groups": ["others"]}, "no role"), ({"aud": "another-app"}, "InvalidAudience"), ({"iss": "https://evil.example"}, "InvalidIssuer"),
    ({"exp": 1000}, "ExpiredSignature"), ({"nonce": "stolen"}, "another browser")])  # fmt: skip
def test_a_token_that_does_not_fit_is_refused(company, claims, problem):
    company.idp.claims = dict(claims)
    http, r = sign_in(company)
    assert problem.replace(" ", "+") in r.headers["location"] and http.get("/api/me").status_code == 401


def test_forged_and_replayed_sign_ins_are_refused(company):
    company.idp.algorithm = "HS256"  # signed with something else than the provider's private key
    http, r = sign_in(company)
    assert "problem" in r.headers["location"] and http.get("/api/me").status_code == 401
    company.idp.algorithm = "RS256"
    _, r = sign_in(company, lambda q: q.update(state="guessed"))
    assert "not+started+here" in r.headers["location"]
    fresh = TestClient(company.console, base_url="https://console.example", follow_redirects=False)
    assert "problem" in fresh.get("/api/sso/callback", params={"code": "c", "state": "s"}).headers["location"]
    http, _ = sign_in(company)
    http.get("/api/sso/start")
    kept = http.cookies["sso"]
    fresh.cookies.set("session", kept)
    assert fresh.get("/api/me").status_code == 401  # one kind of cookie is no use as the other


def test_new_keys_at_the_provider(company):
    sign_in(company)
    company.idp.rotate()
    http, r = sign_in(company)
    assert "problem" in r.headers["location"]  # asked a moment ago, so it doesn't ask again at once
    sso = next(c.cell_contents for f in company.console.routes if getattr(f, "path", "") == "/api/sso/start"
               for c in f.endpoint.__closure__ if isinstance(c.cell_contents, Sso))  # fmt: skip
    sso._keys = (-1e9, sso._keys[1])
    assert sign_in(company)[0].get("/api/me").status_code == 200


def test_the_session_ends_and_bad_settings_do_not_start(company, monkeypatch):
    http, _ = sign_in(company)
    real = time.time
    monkeypatch.setattr("console.app.time.time", lambda: real() + 3700)
    assert http.get("/api/me").status_code == 401
    good = {"issuer": ISSUER, "client_id": "c", "client_secret_env": "X", "redirect_uri": "https://c/x", "roles": {}}
    for bad in ({"issuer": "http://login.example"}, {"roles": {"a": "boss"}}):
        with pytest.raises(SystemExit):
            Sso(SsoConfig(**(good | bad)))


# -- customers -------------------------------------------------------------------------------


def test_each_customer_gets_its_own_everything(tmp_path):
    a = create("acme", tmp_path, "demo", 9000, 9001)
    b = create("bolt", tmp_path, "lending", 9010, 9011)
    env = [dict(x.split("=", 1) for x in (f / "secrets.env").read_text().splitlines()) for f in (a, b)]
    for k in ("DATA_KEY", "GATEWAY_TOKEN", "POSTGRES_PASSWORD", "DATABASE_URL"):
        assert env[0][k] != env[1][k]
    assert os.stat(a / "secrets.env").st_mode & 0o077 == 0 and os.stat(a).st_mode & 0o077 == 0
    Fernet(env[0]["DATA_KEY"].encode())
    one, two = (yaml.safe_load((f / "compose.yaml").read_text()) for f in (a, b))
    assert one["name"] != two["name"] and one["networks"]["inside"]["internal"] and "ports" not in one["services"]["db"]
    secrets_ = [env[0][k] for k in ("DATA_KEY", "GATEWAY_TOKEN", "POSTGRES_PASSWORD")]
    assert not any(s in (a / "compose.yaml").read_text() for s in secrets_)
    for args, why in ((("acme", tmp_path, "demo", 1, 2), "already exists"), (("coil", tmp_path, "demo", 9000, 2), "one of these ports"),
                      (("../x", tmp_path, "demo", 1, 2), "lower-case")):  # fmt: skip
        with pytest.raises(Refused, match=why):
            create(*args)


def test_one_customer_cannot_reach_another(tmp_path):
    a, b = (World(f"sqlite:///{tmp_path}/{n}.db") for n in "ab")
    b.settings.gateway_token = "another-gateway-token-456"
    b_app, *_ = b.p.gateway()
    t = make_ticket(1)
    a.live(t)
    body = {"model": "large-model", "messages": [{"role": "user", "content": "x"}]}
    stolen = TestClient(b_app).post("/v1/chat/completions", json=body, headers=dict(a.http.headers))
    assert stolen.status_code == 401
    with a.store.engine.connect() as c:
        sealed = c.execute(sa.text("select arguments from tool_call limit 1")).scalar_one()
    a.store.cipher.open(sealed)
    with pytest.raises(InvalidToken):  # even with a copy of the database, another customer's key opens nothing
        b.store.cipher.open(sealed)
    assert a.store.cipher.mac("x") != b.store.cipher.mac("x")  # so placeholders can't be matched across customers
    assert isinstance(a.store.cipher, Cipher) and b.rows(run) == [] and a.rows(run)

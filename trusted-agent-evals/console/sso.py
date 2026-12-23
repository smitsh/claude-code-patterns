"""Sign in with the company's own identity provider (OpenID Connect), instead of tokens handed out by hand.

OIDC_CONFIG names a YAML file:

    issuer: https://login.example.com
    client_id: agent-console
    client_secret_env: OIDC_CLIENT_SECRET   # the variable that holds it, never the secret itself
    redirect_uri: https://console.example.com/api/sso/callback
    claim: groups                           # the claim that says what someone may do
    roles: {agent-approvers: approver, agent-reviewers: reviewer, leadership: executive}
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
import yaml

from core.config import Strict
from core.store import Refused

ALGORITHMS = ["RS256", "ES256", "PS256"]  # never "none", and never one that a public key could be misused for
SESSION_S = 3600  # someone who loses access at the provider is out within the hour


class SsoConfig(Strict):
    issuer: str
    client_id: str
    client_secret_env: str
    redirect_uri: str
    claim: str = "groups"
    roles: dict[str, str]
    scopes: str = "openid profile email"


class Sso:
    def __init__(self, cfg: SsoConfig, http: httpx.Client | None = None):
        from console.app import ROLES

        wrong = set(cfg.roles.values()) - set(ROLES)
        if wrong:
            raise SystemExit(f"OIDC_CONFIG names roles that don't exist: {', '.join(sorted(wrong))}")
        for url in (cfg.issuer, cfg.redirect_uri):
            u = urlsplit(url)
            if u.scheme != "https" and u.hostname not in ("localhost", "127.0.0.1"):
                raise SystemExit("OIDC_CONFIG: issuer and redirect_uri must use https")
        self.cfg, self.http = cfg, http or httpx.Client(timeout=10)
        self._about: dict[str, Any] | None = None
        self._keys: tuple[float, dict[str, Any]] = (-1e9, {})

    @classmethod
    def load(cls, path: str) -> Sso | None:
        return cls(SsoConfig.model_validate(yaml.safe_load(Path(path).read_text()))) if path else None

    def _get(self, url: str) -> dict[str, Any]:
        try:
            r = self.http.get(url)
            r.raise_for_status()
            return r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise Refused("the identity provider could not be reached") from e

    def about(self) -> dict[str, Any]:
        if self._about is None:
            found = self._get(self.cfg.issuer.rstrip("/") + "/.well-known/openid-configuration")
            if found.get("issuer", "").rstrip("/") != self.cfg.issuer.rstrip("/"):
                raise Refused("the identity provider gives another name than the one configured")
            self._about = found
        return self._about

    def begin(self) -> tuple[str, dict[str, str]]:
        """(where to send the browser, what to remember until it is back)"""
        kept = {
            "state": secrets.token_urlsafe(24),
            "nonce": secrets.token_urlsafe(24),
            "verifier": secrets.token_urlsafe(48),
        }
        challenge = base64.urlsafe_b64encode(hashlib.sha256(kept["verifier"].encode()).digest()).rstrip(b"=").decode()
        ask = {"response_type": "code", "client_id": self.cfg.client_id, "redirect_uri": self.cfg.redirect_uri,
               "scope": self.cfg.scopes, "state": kept["state"], "nonce": kept["nonce"], "code_challenge": challenge,
               "code_challenge_method": "S256"}  # fmt: skip
        return f"{self.about()['authorization_endpoint']}?{urlencode(ask)}", kept

    def finish(self, code: str, state: str, kept: dict[str, str]) -> dict[str, str]:
        """{name, role} of the person, or Refused."""
        if not kept or not secrets.compare_digest(state.encode(), kept["state"].encode()):
            raise Refused("this sign-in was not started here, or took too long; try again")
        try:
            r = self.http.post(self.about()["token_endpoint"], data={
                "grant_type": "authorization_code", "code": code, "redirect_uri": self.cfg.redirect_uri,
                "client_id": self.cfg.client_id, "client_secret": os.environ.get(self.cfg.client_secret_env, ""),
                "code_verifier": kept["verifier"]})  # fmt: skip
            r.raise_for_status()
            token = r.json()["id_token"]
        except (httpx.HTTPError, ValueError, KeyError) as e:
            raise Refused("the identity provider did not confirm this sign-in") from e
        claims = self._verified(token)
        if not secrets.compare_digest(str(claims.get("nonce", "")).encode(), kept["nonce"].encode()):
            raise Refused("this sign-in belongs to another browser session")
        return {"name": self._name(claims), "role": self._role(claims)}

    def _verified(self, token: str) -> dict[str, Any]:
        try:
            key = self._key(jwt.get_unverified_header(token).get("kid"))
            return jwt.decode(token, key, algorithms=ALGORITHMS, audience=self.cfg.client_id, issuer=self.about()["issuer"],
                              leeway=60, options={"require": ["exp", "iat", "sub", "aud", "iss"]})  # fmt: skip
        except jwt.PyJWTError as e:
            raise Refused(f"the identity provider's answer is not valid ({type(e).__name__})") from e

    def _key(self, kid: str | None) -> Any:
        at, keys = self._keys
        if (
            kid not in keys and time.monotonic() - at > 10
        ):  # providers change their keys; look again, but not on every try
            found = self._get(self.about()["jwks_uri"])
            keys = {k.key_id: k.key for k in jwt.PyJWKSet.from_dict(found).keys}
            self._keys = (time.monotonic(), keys)
        if kid not in keys:
            raise jwt.InvalidKeyError("unknown key")
        return keys[kid]

    def _name(self, claims: dict[str, Any]) -> str:
        # Approvals are recorded under this name, so an address that nobody has verified won't do.
        mail = claims.get("email") if claims.get("email_verified") is not False else None
        return str(mail or claims.get("preferred_username") or claims["sub"])

    def _role(self, claims: dict[str, Any]) -> str:
        from console.app import ROLES

        held = claims.get(self.cfg.claim) or []
        mine = [self.cfg.roles[g] for g in ([held] if isinstance(held, str) else held) if g in self.cfg.roles]
        if not mine:
            raise Refused("your account has no role in this console; ask whoever manages access to it")
        return max(mine, key=lambda r: len(ROLES[r]))

"""Replace personal data with stable pseudonyms before a claim is stored for replay.

The same value always maps to the same token, so lookups and field comparisons still work. This is
pattern- and key-based: have someone check a sample of real output before relying on it.
"""

from __future__ import annotations

import re
from typing import Any

from gateway.blobs import Cipher

# JSON keys whose values are personal, and the token prefix each gets.
KEYS = {
    "claimant_name": "NAME",
    "insured_name": "NAME",
    "contact_name": "NAME",
    "full_name": "NAME",
    "first_name": "NAME",
    "last_name": "NAME",
    "address": "ADDR",
    "property_address": "ADDR",
    "mailing_address": "ADDR",
    "street": "ADDR",
    "email": "EMAIL",
    "phone": "PHONE",
    "date_of_birth": "DOB",
    "dob": "DOB",
    "ssn": "SSN",
    "bank_account": "ACCT",
    "policy_number": "POLICY",
}
PATTERNS = [
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")),
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("CARD", re.compile(r"\b(?:\d[ -]?){12,18}\d\b")),
    ("PHONE", re.compile(r"(?<![\w-])(?:\+?1[-. ]?)?(?:\(\d{3}\) ?|\d{3}[-. ])\d{3}[-. ]\d{4}\b")),
]
TOKEN = re.compile(r"\[[A-Z]+-[0-9a-f]{10}\]")


class Redactor:
    def __init__(self, cipher: Cipher):
        self._cipher = cipher

    def token(self, kind: str, value: str) -> str:
        return f"[{kind}-{self._cipher.mac(f'pii:{kind}:{value}')[:10]}]"

    def record(self, record: Any) -> Any:
        """Redact one claim as a whole: a name found under a key is also removed from free text."""
        known: dict[str, str] = {}
        self._collect(record, known)
        literal = None
        if known:
            longest_first = sorted(known, key=len, reverse=True)
            literal = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, longest_first)) + r")(?!\w)")
        return self._walk(record, known, literal)

    def _collect(self, node: Any, known: dict[str, str]) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                kind = KEYS.get(key.lower())
                if kind and isinstance(value, str | int) and str(value).strip():
                    value = str(value)
                    if TOKEN.fullmatch(value):
                        continue
                    known[value] = self.token(kind, value)
                    if kind == "NAME":
                        for part in re.findall(r"[^\W\d_]{3,}", value):
                            known.setdefault(part, self.token(kind, part))
                else:
                    self._collect(value, known)
        elif isinstance(node, list):
            for value in node:
                self._collect(value, known)

    def _walk(self, node: Any, known: dict[str, str], literal: re.Pattern | None) -> Any:
        if isinstance(node, dict):
            return {
                k: known.get(str(v), v)
                if k.lower() in KEYS and isinstance(v, str | int)
                else self._walk(v, known, literal)
                for k, v in node.items()
            }
        if isinstance(node, list):
            return [self._walk(v, known, literal) for v in node]
        if isinstance(node, str):
            if literal:
                node = literal.sub(lambda m: known[m.group(0)], node)
            for kind, pattern in PATTERNS:
                node = pattern.sub(lambda m, kind=kind: self.token(kind, m.group(0)), node)
        return node

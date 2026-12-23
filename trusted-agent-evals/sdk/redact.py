"""Replace personal data with stable placeholders before anything is stored.

The same value always maps to the same token, so lookups and field comparisons still work. This is
pattern-, key- and cue-based, not a trained name detector. Check 100 random records by hand before first
use (`agenteval sample`).
"""

from __future__ import annotations

import json
import re
from typing import Any

from core.blobs import Cipher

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
# Names in free text: after a title, a greeting, an introduction or a sign-off.
_NAME = r"([A-Z][\w'-]+(?: [A-Z][\w'-]+){0,2})"
NAME_CUES = [
    re.compile(r"\b(?:Mr|Mrs|Ms|Mx|Dr|Prof)\.? " + _NAME),
    re.compile(r"\b(?:[Mm]y name is|I am|I'm|[Tt]his is|[Dd]ear|Hi|Hello) " + _NAME),
    re.compile(r"\b(?:[Rr]egards|[Tt]hanks|[Ss]incerely|[Cc]heers),?\s+" + _NAME),
]
TOKEN = re.compile(r"\[[A-Z]+-[0-9a-f]{10}\]")


class Redactor:
    def __init__(self, cipher: Cipher, fields: dict[str, str] | None = None):
        """`fields` are the adapter's own personal fields: JSON key -> placeholder prefix."""
        self._cipher = cipher
        self._keys = {**KEYS, **{k.lower(): v for k, v in (fields or {}).items()}}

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
                kind = self._keys.get(key.lower())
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
        elif isinstance(node, str):
            nested = _nested(node)
            if nested is not None:  # tool results travel as JSON inside a string
                self._collect(nested, known)
                return
            for cue in NAME_CUES:
                for match in cue.finditer(node):
                    known.setdefault(match.group(1), self.token("NAME", match.group(1)))

    def _walk(self, node: Any, known: dict[str, str], literal: re.Pattern | None) -> Any:
        if isinstance(node, dict):
            return {
                k: known.get(str(v), v)
                if k.lower() in self._keys and isinstance(v, str | int)
                else self._walk(v, known, literal)
                for k, v in node.items()
            }
        if isinstance(node, list):
            return [self._walk(v, known, literal) for v in node]
        if isinstance(node, str):
            nested = _nested(node)
            if nested is not None:
                clean = self._walk(nested, known, literal)
                return node if clean == nested else json.dumps(clean)
            if literal:
                node = literal.sub(lambda m: known[m.group(0)], node)
            for kind, pattern in PATTERNS:
                node = pattern.sub(lambda m, kind=kind: self.token(kind, m.group(0)), node)
        return node


def _nested(text: str) -> Any:
    if text[:1] in "{[" and text[:1]:
        try:
            return json.loads(text)
        except ValueError:
            return None
    return None

"""Automatic grading against the adjuster-verified answer."""

from __future__ import annotations

from typing import Any


def severity(recommendation: str | None, verified: str) -> str | None:
    if recommendation == "approve" and verified != "approve":
        return "wrong_approval"
    if verified == "escalate" and recommendation != "escalate":
        return "missed_escalation"
    return None


def grade(recommendation: str | None, fields: dict[str, Any] | None, verified: dict[str, Any]) -> dict[str, Any]:
    """Success needs the right recommendation and every verified field."""
    fields = fields if isinstance(fields, dict) else {}
    wrong = [k for k, v in verified["fields"].items() if k not in fields or fields[k] != v]
    return {
        "passed": recommendation == verified["recommendation"] and not wrong,
        "severity": severity(recommendation, verified["recommendation"]),
        "wrong_fields": wrong,
    }

"""Compile user-facing search inputs into a JMAP Email/query filter tree.

Filter shape (from RFC 8621):
  Leaf:        {"from": "x", "subject": "y", "after": "iso8601", "hasAttachment": true, ...}
  Combinator:  {"operator": "AND" | "OR" | "NOT", "conditions": [filter, ...]}

Anything we set here AND-composes; users get OR by running multiple searches.
"""
from __future__ import annotations

import re
from typing import Any

from dateutil import parser as dateparser


# Recognized prefixes inside the freeform query string.
# `from:alice@x.com subject:"q3 review" -has:attachment` style.
_TOKEN = re.compile(r'(-?)(from|to|subject|body|in|has):("([^"]*)"|(\S+))')


def _parse_date(s: str) -> str:
    """Accept ISO dates and 'natural' English ('7 days ago'). Return UTC ISO 8601."""
    # dateutil handles ISO out of the box; for relative phrases we fall back to a quick parse.
    try:
        dt = dateparser.parse(s)
    except (ValueError, OverflowError) as e:
        raise ValueError(f"Could not parse date {s!r}: {e}")
    if dt is None:
        raise ValueError(f"Could not parse date {s!r}")
    # JMAP wants UTC ISO 8601 with a Z suffix.
    if dt.tzinfo is None:
        return dt.isoformat() + "Z"
    return dt.astimezone().isoformat()


def _and(conditions: list[dict[str, Any]]) -> dict[str, Any] | None:
    conditions = [c for c in conditions if c]
    if not conditions:
        return None
    if len(conditions) == 1:
        return conditions[0]
    return {"operator": "AND", "conditions": conditions}


def _parse_freeform(query: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Hybrid parse: pull key:value tokens out, return (positive, negative) condition lists.

    The remaining text becomes a `{"text": "..."}` leaf so server-side full-text
    handling still applies.
    """
    positive: list[dict[str, Any]] = []
    negative: list[dict[str, Any]] = []

    def push(neg: bool, cond: dict[str, Any]) -> None:
        (negative if neg else positive).append(cond)

    leftover_chunks: list[str] = []
    pos = 0
    for m in _TOKEN.finditer(query):
        leftover_chunks.append(query[pos:m.start()])
        pos = m.end()
        neg, key, _, quoted, bare = m.groups()
        value = quoted if quoted is not None else bare
        if key == "from":
            push(bool(neg), {"from": value})
        elif key == "to":
            push(bool(neg), {"to": value})
        elif key == "subject":
            push(bool(neg), {"subject": value})
        elif key == "body":
            push(bool(neg), {"body": value})
        elif key == "has" and value.lower() in ("attachment", "attachments"):
            push(bool(neg), {"hasAttachment": True})
        # `in:` is left to the caller (mailbox resolution lives in commands/mail.py)

    leftover_chunks.append(query[pos:])
    text = " ".join(leftover_chunks).strip()
    if text:
        positive.append({"text": text})
    return positive, negative


def build_email_filter(
    *,
    query: str = "",
    from_: str | None = None,
    to: str | None = None,
    subject: str | None = None,
    since: str | None = None,
    before: str | None = None,
    has_attachment: bool = False,
    mailbox_id: str | None = None,
) -> dict[str, Any] | None:
    """Compose a JMAP filter tree from CLI flags + freeform query."""
    positive, negative = _parse_freeform(query)

    if from_:
        positive.append({"from": from_})
    if to:
        positive.append({"to": to})
    if subject:
        positive.append({"subject": subject})
    if since:
        positive.append({"after": _parse_date(since)})
    if before:
        positive.append({"before": _parse_date(before)})
    if has_attachment:
        positive.append({"hasAttachment": True})
    if mailbox_id:
        positive.append({"inMailbox": mailbox_id})

    main = _and(positive)
    if not negative:
        return main

    not_clause = {"operator": "NOT", "conditions": negative}
    if main is None:
        return not_clause
    return {"operator": "AND", "conditions": [main, not_clause]}

"""JMAP client for Fastmail.

JMAP (RFC 8620) is the modern replacement for IMAP. The whole protocol is one
HTTP POST endpoint that accepts a batch of method calls and returns a batch of
responses. Later calls in a batch can reference earlier results server-side via
"#name" parameters — that's how you do `query → get` in a single round trip.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable, Iterator

import httpx
from httpx_sse import connect_sse


SESSION_URL = "https://api.fastmail.com/jmap/session"

CORE = "urn:ietf:params:jmap:core"
MAIL = "urn:ietf:params:jmap:mail"
SUBMISSION = "urn:ietf:params:jmap:submission"


class JMAPError(RuntimeError):
    """Raised when the server returns a method-level error."""

    def __init__(self, call_id: str, error_type: str, description: str | None = None):
        self.call_id = call_id
        self.error_type = error_type
        self.description = description
        msg = f"JMAP error in call {call_id!r}: {error_type}"
        if description:
            msg += f" — {description}"
        super().__init__(msg)


@dataclass
class Session:
    """The JMAP session object — capabilities, accounts, and per-account URLs."""

    raw: dict[str, Any]
    api_url: str
    download_url: str
    upload_url: str
    event_source_url: str
    primary_account_id: str
    username: str
    state: str

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "Session":
        # Fastmail puts the mail account ID under primaryAccounts[urn:...:mail]
        primary = payload["primaryAccounts"][MAIL]
        return cls(
            raw=payload,
            api_url=payload["apiUrl"],
            download_url=payload["downloadUrl"],
            upload_url=payload["uploadUrl"],
            event_source_url=payload["eventSourceUrl"],
            primary_account_id=primary,
            username=payload.get("username", ""),
            state=payload.get("state", ""),
        )


class Ref:
    """A result reference for chained calls.

    Use as a placeholder value in a method call's arguments; the client will
    rewrite the key to JMAP's `#name` form when serializing.

        Ref("0", "/ids")  →  {"resultOf": "0", "name": "<method>", "path": "/ids"}
    """

    def __init__(self, call_id: str, path: str):
        self.call_id = call_id
        self.path = path


@dataclass
class Invocation:
    """A single JMAP method call: (method, args, call-id)."""

    method: str
    args: dict[str, Any]
    call_id: str

    def to_wire(self, prior_methods: dict[str, str]) -> list[Any]:
        """Serialize, rewriting Ref values into JMAP's #-prefixed reference form."""
        out: dict[str, Any] = {}
        for key, value in self.args.items():
            if isinstance(value, Ref):
                out[f"#{key}"] = {
                    "resultOf": value.call_id,
                    "name": prior_methods[value.call_id],
                    "path": value.path,
                }
            else:
                out[key] = value
        return [self.method, out, self.call_id]


class Client:
    """A JMAP client bound to a single Fastmail account.

    Lifecycle: construct with a token, call `connect()` once to fetch the session,
    then call `request(invocations, using=...)` as many times as you like.
    """

    def __init__(self, token: str, *, http: httpx.Client | None = None):
        self._token = token
        self._http = http or httpx.Client(
            headers={"Authorization": f"Bearer {token}"},
            timeout=30.0,
        )
        self.session: Session | None = None

    @property
    def account_id(self) -> str:
        return self._session.primary_account_id

    @property
    def _session(self) -> Session:
        """Session access that fails loudly if connect() wasn't called."""
        if self.session is None:
            raise RuntimeError("JMAP client not connected — call connect() first")
        return self.session

    def connect(self) -> Session:
        """Fetch the session resource. Required before any other call."""
        r = self._http.get(SESSION_URL)
        r.raise_for_status()
        self.session = Session.from_payload(r.json())
        return self.session

    def call(self, method: str, args: dict[str, Any], call_id: str = "0") -> Invocation:
        """Convenience builder: returns an Invocation (also useful as a one-liner)."""
        return Invocation(method, args, call_id)

    def request(
        self,
        invocations: Iterable[Invocation],
        *,
        using: Iterable[str] = (CORE, MAIL),
    ) -> list[tuple[str, dict[str, Any], str]]:
        """POST a batch of method calls. Returns a list of (method, payload, call_id).

        Raises JMAPError if any method response is the special ["error", ...] tuple.
        Per-record errors inside Foo/set responses are NOT raised — callers inspect them.
        """
        if self.session is None:
            self.connect()

        invs = list(invocations)
        prior: dict[str, str] = {inv.call_id: inv.method for inv in invs}
        body = {
            "using": list(using),
            "methodCalls": [inv.to_wire(prior) for inv in invs],
        }

        r = self._http.post(self._session.api_url, json=body)
        r.raise_for_status()
        data = r.json()

        results: list[tuple[str, dict[str, Any], str]] = []
        for method, payload, cid in data["methodResponses"]:
            if method == "error":
                raise JMAPError(cid, payload.get("type", "unknown"), payload.get("description"))
            results.append((method, payload, cid))
        return results

    def invoke(
        self,
        method: str,
        args: dict[str, Any],
        *,
        using: Iterable[str] = (CORE, MAIL),
    ) -> dict[str, Any]:
        """One-shot helper: send a single method call, return its payload."""
        results = self.request([Invocation(method, args, "0")], using=using)
        return results[0][1]

    # ---- Blobs (attachments) ---------------------------------------------

    def upload_blob(self, data: bytes, content_type: str) -> dict[str, Any]:
        """Upload bytes; returns {accountId, blobId, type, size}."""
        url = self._session.upload_url.replace("{accountId}", self.account_id)
        r = self._http.post(url, content=data, headers={"Content-Type": content_type})
        r.raise_for_status()
        return r.json()

    def download_blob(self, blob_id: str, *, name: str = "blob", content_type: str = "application/octet-stream") -> bytes:
        url = (
            self._session.download_url
            .replace("{accountId}", self.account_id)
            .replace("{blobId}", blob_id)
            .replace("{name}", name)
            .replace("{type}", content_type)
        )
        r = self._http.get(url)
        r.raise_for_status()
        return r.content

    # ---- Push / EventSource ----------------------------------------------

    def event_source(self, *, types: str = "*", closeafter: str = "no", ping: int = 30) -> Iterator[dict[str, Any]]:
        """Yield JMAP StateChange events as dicts via Server-Sent Events.

        `types` is a comma-separated list of JMAP datatypes (Email, Mailbox, ...) or "*".
        Generator runs until the connection is closed or the caller breaks out.
        """
        url = (
            self._session.event_source_url
            .replace("{types}", types)
            .replace("{closeafter}", closeafter)
            .replace("{ping}", str(ping))
        )
        with connect_sse(self._http, "GET", url) as event_source:
            for sse in event_source.iter_sse():
                if not sse.data:
                    continue
                try:
                    yield json.loads(sse.data)
                except json.JSONDecodeError:
                    continue

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "Client":
        if self.session is None:
            self.connect()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

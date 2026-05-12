"""Compose, save drafts, send, scheduled send, manage identities.

Sending in JMAP is a two-step dance:
  1. Email/set create — put the message in the Drafts mailbox with $draft keyword.
  2. EmailSubmission/set create — submit it for delivery. On success, server-side
     `onSuccessUpdateEmail` removes the $draft keyword and moves it to Sent.

Scheduled send: include `delay` or `holdUntil` in the EmailSubmission envelope.
"""
from __future__ import annotations

import mimetypes
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

import typer
from dateutil import parser as dateparser

from .. import output
from ..jmap import Client, Invocation, SUBMISSION

app = typer.Typer(help="Compose and send mail.", no_args_is_help=False, invoke_without_command=True)
identities_app = typer.Typer(help="List send-from identities.", no_args_is_help=True)
drafts_app = typer.Typer(help="Create, list, edit, and send drafts.", no_args_is_help=True)

connect: Callable[[typer.Context], Client]  # type: ignore[assignment]


# ---- helpers ----------------------------------------------------------------

def _addr_list(s: str | None) -> list[dict[str, Any]] | None:
    """Parse a comma-separated 'Name <addr>, addr2' string into JMAP EmailAddress list."""
    if not s:
        return None
    out: list[dict[str, Any]] = []
    for chunk in [c.strip() for c in s.split(",") if c.strip()]:
        if "<" in chunk and chunk.endswith(">"):
            name, _, rest = chunk.partition("<")
            out.append({"name": name.strip() or None, "email": rest[:-1].strip()})
        else:
            out.append({"email": chunk})
    return out


def _editor_compose() -> tuple[str, str]:
    """Open $EDITOR with a stub; return (subject, body) parsed from headers + body."""
    editor = os.environ.get("EDITOR", "vi")
    template = (
        "Subject: \n"
        "\n"
        "# Lines starting with # are ignored. Body goes below the blank line.\n"
        "\n"
    )
    with tempfile.NamedTemporaryFile("w+", suffix=".eml", delete=False) as f:
        f.write(template)
        path = f.name
    try:
        subprocess.call([editor, path])
        text = Path(path).read_text()
    finally:
        os.unlink(path)

    lines = text.splitlines()
    subject = ""
    body_start = 0
    for i, line in enumerate(lines):
        if not line.strip():
            body_start = i + 1
            break
        if line.lower().startswith("subject:"):
            subject = line.split(":", 1)[1].strip()
    body = "\n".join(l for l in lines[body_start:] if not l.startswith("#"))
    return subject, body.strip()


def _resolve_identity(client: Client, identity_email: str | None) -> dict[str, Any]:
    """Pick an Identity record. If None, use the first one (Fastmail's default address)."""
    payload = client.invoke(
        "Identity/get",
        {"accountId": client.account_id, "ids": None},
        using=("urn:ietf:params:jmap:core", SUBMISSION),
    )
    identities = payload.get("list", [])
    if not identities:
        raise typer.BadParameter("No identities found on this account.")
    if identity_email:
        for i in identities:
            if i.get("email", "").lower() == identity_email.lower():
                return i
        raise typer.BadParameter(f"No identity matching {identity_email!r}")
    return identities[0]


def _find_role(client: Client, role: str) -> str:
    """Find a mailbox by role and return its ID. Raises if missing."""
    payload = client.invoke("Mailbox/get", {"accountId": client.account_id, "ids": None})
    for m in payload.get("list", []):
        if (m.get("role") or "") == role:
            return m["id"]
    raise typer.BadParameter(f"No mailbox with role={role!r}")


def _build_email_record(
    *,
    identity: dict[str, Any],
    drafts_id: str,
    to: list[dict[str, Any]],
    cc: list[dict[str, Any]] | None,
    bcc: list[dict[str, Any]] | None,
    subject: str,
    body: str,
    attachments: list[dict[str, Any]] | None,
    is_draft: bool = True,
) -> dict[str, Any]:
    """Construct an Email record ready for Email/set create."""
    keywords = {"$seen": True}
    if is_draft:
        keywords["$draft"] = True

    body_part = {"partId": "body", "type": "text/plain"}
    record: dict[str, Any] = {
        "from": [{"name": identity.get("name") or None, "email": identity["email"]}],
        "to": to,
        "subject": subject,
        "keywords": keywords,
        "mailboxIds": {drafts_id: True},
        "bodyValues": {"body": {"value": body, "charset": "utf-8"}},
        "textBody": [body_part],
    }
    if cc:
        record["cc"] = cc
    if bcc:
        record["bcc"] = bcc
    if attachments:
        record["attachments"] = attachments
    return record


def _upload_attachments(client: Client, paths: list[Path]) -> list[dict[str, Any]]:
    """Upload local files as JMAP blobs, return Email-attachment records."""
    out: list[dict[str, Any]] = []
    for p in paths:
        if not p.exists():
            raise typer.BadParameter(f"Attachment not found: {p}")
        ctype, _ = mimetypes.guess_type(p.name)
        ctype = ctype or "application/octet-stream"
        blob = client.upload_blob(p.read_bytes(), ctype)
        out.append({"blobId": blob["blobId"], "name": p.name, "type": ctype, "size": blob["size"]})
    return out


# ---- send -------------------------------------------------------------------

def _send_or_draft(
    ctx: typer.Context,
    *,
    to: str,
    subject: str | None,
    body: str | None,
    body_file: str | None,
    cc: str | None,
    bcc: str | None,
    from_: str | None,
    attach: list[str],
    schedule_at: str | None,
    save_only: bool,
):
    client = connect(ctx)
    try:
        if body_file == "-":
            import sys as _sys
            body_text = _sys.stdin.read()
        elif body_file:
            body_text = Path(body_file).read_text()
        elif body is not None:
            body_text = body
        else:
            edited_subject, edited_body = _editor_compose()
            subject = subject or edited_subject
            body_text = edited_body

        to_list = _addr_list(to)
        if not to_list:
            output.err("--to is required")
            raise typer.Exit(2)

        identity = _resolve_identity(client, from_)
        drafts_id = _find_role(client, "drafts")
        attachments = _upload_attachments(client, [Path(a) for a in attach]) if attach else None

        record = _build_email_record(
            identity=identity,
            drafts_id=drafts_id,
            to=to_list,
            cc=_addr_list(cc),
            bcc=_addr_list(bcc),
            subject=subject or "(no subject)",
            body=body_text,
            attachments=attachments,
            is_draft=True,
        )

        # Step 1: create the draft.
        invs = [
            Invocation(
                "Email/set",
                {"accountId": client.account_id, "create": {"draft": record}},
                "0",
            )
        ]

        if not save_only:
            sent_id = _find_role(client, "sent")
            envelope = {
                "identityId": identity["id"],
                # JMAP "creation reference": "#<creationId>" resolves to the id of the
                # record just created in this same request under that key — here, "draft"
                # in the Email/set call above. (RFC 8620 §5.3) Nested fields can't use
                # the result-reference (#param) form, so this is the right tool.
                "emailId": "#draft",
                "envelope": {
                    "mailFrom": {"email": identity["email"]},
                    "rcptTo": [
                        {"email": a["email"]}
                        for group in (to_list, _addr_list(cc) or [], _addr_list(bcc) or [])
                        for a in group
                    ],
                },
                # On successful submission: remove $draft and move from Drafts → Sent.
                # NOTE: server applies these via onSuccessUpdateEmail in the submission call.
            }
            if schedule_at:
                # JMAP submission supports `holdUntil` (ISO 8601 absolute) or `holdFor` (seconds).
                hold_until = dateparser.parse(schedule_at)
                if hold_until is None:
                    raise typer.BadParameter(f"Bad schedule time: {schedule_at!r}")
                if hold_until.tzinfo is None:
                    envelope["holdUntil"] = hold_until.isoformat() + "Z"
                else:
                    envelope["holdUntil"] = hold_until.astimezone().isoformat()

            invs.append(
                Invocation(
                    "EmailSubmission/set",
                    {
                        "accountId": client.account_id,
                        "create": {"sub": envelope},
                        "onSuccessUpdateEmail": {
                            "#sub": {
                                f"mailboxIds/{drafts_id}": None,
                                f"mailboxIds/{sent_id}": True,
                                "keywords/$draft": None,
                            }
                        },
                    },
                    "1",
                )
            )

        results = client.request(invs, using=("urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail", SUBMISSION))

        # Surface any per-record errors that JMAP buries in the response.
        for method, payload, _ in results:
            if not_created := payload.get("notCreated"):
                output.err(f"{method} notCreated: {not_created}")
                raise typer.Exit(1)

        if save_only:
            output.info("[green]✓[/green] Draft saved")
        elif schedule_at:
            output.info(f"[green]✓[/green] Scheduled for {schedule_at}")
        else:
            output.info("[green]✓[/green] Sent")
    finally:
        client.close()


@app.callback(invoke_without_command=True)
def compose_root(
    ctx: typer.Context,
    to: str = typer.Option(None, "--to", "-t", help='Recipient(s), comma-separated.'),
    subject: str | None = typer.Option(None, "--subject", "-s"),
    body: str | None = typer.Option(None, "--body", "-b"),
    body_file: str | None = typer.Option(None, "--body-file", "-f", help='Read body from file (use "-" for stdin).'),
    cc: str | None = typer.Option(None, "--cc"),
    bcc: str | None = typer.Option(None, "--bcc"),
    from_: str | None = typer.Option(None, "--from", help="Send-as identity email."),
    attach: list[str] = typer.Option([], "--attach", "-a", help="File(s) to attach. Repeatable."),
    schedule_at: str | None = typer.Option(None, "--at", help="Schedule send for an absolute time (ISO or natural)."),
    save_only: bool = typer.Option(False, "--save-only", help="Save as draft, don't send."),
):
    """`fastmail compose --to ... --subject ...` to send. Without flags, opens $EDITOR."""
    if ctx.invoked_subcommand is not None:
        return
    if not to:
        output.err("--to is required (use `fastmail drafts ...` for draft management).")
        raise typer.Exit(2)
    _send_or_draft(
        ctx,
        to=to,
        subject=subject,
        body=body,
        body_file=body_file,
        cc=cc,
        bcc=bcc,
        from_=from_,
        attach=attach,
        schedule_at=schedule_at,
        save_only=save_only,
    )


# ---- identities -------------------------------------------------------------

@identities_app.command("ls")
def identities_ls(ctx: typer.Context):
    """List your Fastmail identities (send-from addresses)."""
    client = connect(ctx)
    try:
        payload = client.invoke(
            "Identity/get",
            {"accountId": client.account_id, "ids": None},
            using=("urn:ietf:params:jmap:core", SUBMISSION),
        )
        items = payload.get("list", [])
        output.render(
            items,
            table_factory=lambda rows: output.table(
                ["Name", "Email", "ReplyTo", "ID"],
                [
                    (r.get("name", ""), r["email"], (r.get("replyTo") or [{}])[0].get("email", ""), r["id"])
                    for r in rows
                ],
                title="Identities",
            ),
        )
    finally:
        client.close()


# ---- drafts -----------------------------------------------------------------

@drafts_app.command("ls")
def drafts_ls(ctx: typer.Context, limit: int = typer.Option(25, "--limit", "-n")):
    """List drafts."""
    from .mail import _list_emails, _emails_table  # local import: shared helpers
    client = connect(ctx)
    try:
        drafts_id = _find_role(client, "drafts")
        emails = _list_emails(client, filter_={"inMailbox": drafts_id}, limit=limit)
        output.render(emails, table_factory=_emails_table)
    finally:
        client.close()


@drafts_app.command("create")
def drafts_create(
    ctx: typer.Context,
    to: str = typer.Option(..., "--to", "-t"),
    subject: str | None = typer.Option(None, "--subject", "-s"),
    body: str | None = typer.Option(None, "--body", "-b"),
    body_file: str | None = typer.Option(None, "--body-file", "-f"),
    cc: str | None = typer.Option(None, "--cc"),
    bcc: str | None = typer.Option(None, "--bcc"),
    from_: str | None = typer.Option(None, "--from"),
    attach: list[str] = typer.Option([], "--attach", "-a"),
):
    """Create a draft without sending."""
    _send_or_draft(
        ctx, to=to, subject=subject, body=body, body_file=body_file,
        cc=cc, bcc=bcc, from_=from_, attach=attach, schedule_at=None, save_only=True,
    )


@drafts_app.command("send")
def drafts_send(ctx: typer.Context, draft_id: str = typer.Argument(..., metavar="ID")):
    """Send an existing draft by ID."""
    client = connect(ctx)
    try:
        # Re-fetch to find identity + envelope.
        payload = client.invoke(
            "Email/get",
            {"accountId": client.account_id, "ids": [draft_id], "properties": ["from", "to", "cc", "bcc"]},
        )
        items = payload.get("list", [])
        if not items:
            output.err(f"No draft with id {draft_id!r}")
            raise typer.Exit(1)
        msg = items[0]

        from_addr = (msg.get("from") or [{}])[0].get("email", "")
        identity = _resolve_identity(client, from_addr)

        rcpt = []
        for group in (msg.get("to"), msg.get("cc"), msg.get("bcc")):
            for a in group or []:
                rcpt.append({"email": a["email"]})

        drafts_id = _find_role(client, "drafts")
        sent_id = _find_role(client, "sent")

        invs = [
            Invocation(
                "EmailSubmission/set",
                {
                    "accountId": client.account_id,
                    "create": {
                        "sub": {
                            "identityId": identity["id"],
                            "emailId": draft_id,
                            "envelope": {"mailFrom": {"email": identity["email"]}, "rcptTo": rcpt},
                        }
                    },
                    "onSuccessUpdateEmail": {
                        "#sub": {
                            f"mailboxIds/{drafts_id}": None,
                            f"mailboxIds/{sent_id}": True,
                            "keywords/$draft": None,
                        }
                    },
                },
                "0",
            )
        ]
        results = client.request(invs, using=("urn:ietf:params:jmap:core", "urn:ietf:params:jmap:mail", SUBMISSION))
        if not_created := results[0][1].get("notCreated"):
            output.err(f"Submission failed: {not_created}")
            raise typer.Exit(1)
        output.info("[green]✓[/green] Sent")
    finally:
        client.close()

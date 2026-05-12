"""Read-side and non-destructive mail commands.

This module is imported by cli.py, which assigns `connect` to a function that
returns a connected JMAP Client. Keeping the dependency one-way avoids cycles.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable

import typer

from .. import output
from ..jmap import Client, Invocation, Ref
from ..search import build_email_filter

app = typer.Typer(help="Read mail and apply non-destructive changes.", no_args_is_help=True)
mailboxes_app = typer.Typer(help="List and inspect mailboxes.", no_args_is_help=True)

# Assigned by cli.py; declared here so type checkers see the symbol.
connect: Callable[[typer.Context], Client]  # type: ignore[assignment]


# ---- helpers ----------------------------------------------------------------

def _mailbox_index(client: Client) -> dict[str, dict[str, Any]]:
    """Return {mailbox_id: mailbox_record}. One JMAP call."""
    payload = client.invoke("Mailbox/get", {"accountId": client.account_id, "ids": None})
    return {m["id"]: m for m in payload.get("list", [])}


def _resolve_mailbox(client: Client, name_or_role: str, mailboxes: dict[str, dict[str, Any]] | None = None) -> str:
    """Find a mailbox ID by role (e.g. "inbox", "archive") or by name (case-insensitive)."""
    mailboxes = mailboxes or _mailbox_index(client)
    target = name_or_role.lower()
    # 1) match by JMAP role
    for mb in mailboxes.values():
        if (mb.get("role") or "").lower() == target:
            return mb["id"]
    # 2) match by name (path-aware, last segment)
    for mb in mailboxes.values():
        if mb["name"].lower() == target:
            return mb["id"]
    raise typer.BadParameter(f"No mailbox matching {name_or_role!r}")


def _format_addr(addr: dict[str, Any] | None) -> str:
    if not addr:
        return ""
    name = addr.get("name") or ""
    email = addr.get("email") or ""
    return f"{name} <{email}>".strip() if name else email


def _format_addrs(addrs: Iterable[dict[str, Any]] | None) -> str:
    if not addrs:
        return ""
    return ", ".join(_format_addr(a) for a in addrs)


# ---- mailboxes --------------------------------------------------------------

@mailboxes_app.command("ls")
def mailboxes_ls(ctx: typer.Context):
    """List all mailboxes with unread/total counts."""
    client = connect(ctx)
    try:
        boxes = list(_mailbox_index(client).values())
        boxes.sort(key=lambda m: (m.get("sortOrder", 0), m["name"].lower()))
        data = [
            {
                "id": m["id"],
                "name": m["name"],
                "role": m.get("role"),
                "unread": m.get("unreadEmails", 0),
                "total": m.get("totalEmails", 0),
            }
            for m in boxes
        ]
        output.render(
            data,
            table_factory=lambda rows: output.table(
                ["Name", "Role", "Unread", "Total"],
                [(r["name"], r["role"] or "", r["unread"], r["total"]) for r in rows],
                title="Mailboxes",
            ),
        )
    finally:
        client.close()


# ---- mail ls / search -------------------------------------------------------

EMAIL_LIST_PROPS = [
    "id", "threadId", "mailboxIds", "keywords",
    "from", "to", "cc", "subject", "preview",
    "receivedAt", "size", "hasAttachment",
]


def _list_emails(
    client: Client,
    *,
    filter_: dict[str, Any] | None,
    limit: int,
    sort: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Two-call batch: Email/query → Email/get for matched IDs."""
    sort = sort or [{"property": "receivedAt", "isAscending": False}]
    invocations = [
        Invocation(
            "Email/query",
            {
                "accountId": client.account_id,
                "filter": filter_,
                "sort": sort,
                "limit": limit,
                "calculateTotal": True,
            },
            "0",
        ),
        Invocation(
            "Email/get",
            {
                "accountId": client.account_id,
                "ids": Ref("0", "/ids"),
                "properties": EMAIL_LIST_PROPS,
            },
            "1",
        ),
    ]
    results = client.request(invocations)
    # results[1] is Email/get; preserve query order
    by_id = {e["id"]: e for e in results[1][1].get("list", [])}
    return [by_id[i] for i in results[0][1].get("ids", []) if i in by_id]


def _emails_table(rows: list[dict[str, Any]]):
    return output.table(
        ["From", "Subject", "Received", "ID"],
        [
            (
                _format_addrs(e.get("from"))[:40],
                (e.get("subject") or "(no subject)")[:60] + (" 📎" if e.get("hasAttachment") else ""),
                (e.get("receivedAt") or "")[:19],
                e["id"][:12] + "…",
            )
            for e in rows
        ],
        title=f"{len(rows)} message(s)",
    )


@app.command("ls")
def mail_ls(
    ctx: typer.Context,
    mailbox: str = typer.Option("inbox", "--mailbox", "-m", help="Mailbox name or role."),
    limit: int = typer.Option(25, "--limit", "-n"),
    unread: bool = typer.Option(False, "--unread", help="Only unread messages."),
):
    """List messages in a mailbox (defaults to Inbox)."""
    client = connect(ctx)
    try:
        mailbox_id = _resolve_mailbox(client, mailbox)
        f: dict[str, Any] = {"inMailbox": mailbox_id}
        if unread:
            f["notKeyword"] = "$seen"
        emails = _list_emails(client, filter_=f, limit=limit)
        output.render(emails, table_factory=_emails_table)
    finally:
        client.close()


@app.command("search")
def mail_search(
    ctx: typer.Context,
    query: str = typer.Argument("", help='Free-text query, e.g. "invoice" or "from:amgen subject:trial".'),
    from_: str | None = typer.Option(None, "--from"),
    to: str | None = typer.Option(None, "--to"),
    subject: str | None = typer.Option(None, "--subject"),
    since: str | None = typer.Option(None, "--since", help='ISO date or natural like "7 days ago".'),
    before: str | None = typer.Option(None, "--before"),
    has_attachment: bool = typer.Option(False, "--has-attachment"),
    mailbox: str | None = typer.Option(None, "--mailbox", "-m"),
    limit: int = typer.Option(25, "--limit", "-n"),
):
    """Search across all mail. Combines free-text + structured filters with AND."""
    client = connect(ctx)
    try:
        mailbox_id = _resolve_mailbox(client, mailbox) if mailbox else None
        f = build_email_filter(
            query=query,
            from_=from_,
            to=to,
            subject=subject,
            since=since,
            before=before,
            has_attachment=has_attachment,
            mailbox_id=mailbox_id,
        )
        emails = _list_emails(client, filter_=f, limit=limit)
        output.render(emails, table_factory=_emails_table)
    finally:
        client.close()


# ---- mail show / thread -----------------------------------------------------

@app.command("show")
def mail_show(
    ctx: typer.Context,
    email_id: str = typer.Argument(..., metavar="ID"),
    html: bool = typer.Option(False, "--html", help="Prefer HTML body if present."),
):
    """Print a single message with headers + body."""
    client = connect(ctx)
    try:
        body_props = ["htmlBody", "bodyValues"] if html else ["textBody", "bodyValues"]
        payload = client.invoke(
            "Email/get",
            {
                "accountId": client.account_id,
                "ids": [email_id],
                "properties": [
                    "id", "threadId", "from", "to", "cc", "bcc", "replyTo",
                    "subject", "receivedAt", "sentAt", "hasAttachment", "attachments",
                    "preview", *body_props,
                ],
                "fetchAllBodyValues": True,
            },
        )
        items = payload.get("list", [])
        if not items:
            output.err(f"No message with id {email_id!r}")
            raise typer.Exit(1)
        msg = items[0]

        if output.is_json():
            output.render(msg)
            return

        from rich.panel import Panel
        from rich.console import Console
        c = Console()
        header = (
            f"[bold]Subject:[/bold] {msg.get('subject') or '(no subject)'}\n"
            f"[bold]From:[/bold]    {_format_addrs(msg.get('from'))}\n"
            f"[bold]To:[/bold]      {_format_addrs(msg.get('to'))}\n"
            + (f"[bold]Cc:[/bold]      {_format_addrs(msg.get('cc'))}\n" if msg.get("cc") else "")
            + f"[bold]Date:[/bold]    {msg.get('receivedAt', '')}"
        )
        c.print(Panel(header, title="Message", border_style="cyan"))

        body_parts = msg.get("htmlBody" if html else "textBody") or []
        body_values = msg.get("bodyValues") or {}
        for part in body_parts:
            part_id = part.get("partId")
            value = body_values.get(part_id, {}).get("value", "")
            c.print(value)

        atts = msg.get("attachments") or []
        if atts:
            c.print()
            c.print("[bold]Attachments:[/bold]")
            for a in atts:
                c.print(f"  • {a.get('name', '?')} ({a.get('type', '?')}, {a.get('size', 0)} bytes) blob={a.get('blobId')}")
    finally:
        client.close()


@app.command("thread")
def mail_thread(ctx: typer.Context, email_id: str = typer.Argument(..., metavar="ID")):
    """Show all messages in the same thread."""
    client = connect(ctx)
    try:
        # 3-call batch: Email/get(id) → Thread/get(threadId) → Email/get(thread.emailIds)
        invs = [
            Invocation(
                "Email/get",
                {"accountId": client.account_id, "ids": [email_id], "properties": ["threadId"]},
                "0",
            ),
            Invocation(
                "Thread/get",
                {"accountId": client.account_id, "ids": Ref("0", "/list/*/threadId")},
                "1",
            ),
            Invocation(
                "Email/get",
                {
                    "accountId": client.account_id,
                    "ids": Ref("1", "/list/*/emailIds"),
                    "properties": EMAIL_LIST_PROPS,
                },
                "2",
            ),
        ]
        results = client.request(invs)
        emails = results[2][1].get("list", [])
        emails.sort(key=lambda e: e.get("receivedAt") or "")
        output.render(emails, table_factory=_emails_table)
    finally:
        client.close()


# ---- non-destructive state changes -----------------------------------------

def _set_keyword(client: Client, ids: list[str], keyword: str, value: bool) -> None:
    update = {i: {f"keywords/{keyword}": (True if value else None)} for i in ids}
    client.invoke("Email/set", {"accountId": client.account_id, "update": update})


@app.command("read")
def mail_read(ctx: typer.Context, ids: list[str] = typer.Argument(...)):
    """Mark messages as read (sets the $seen keyword)."""
    client = connect(ctx)
    try:
        _set_keyword(client, ids, "$seen", True)
        output.info(f"[green]✓[/green] Marked {len(ids)} as read")
    finally:
        client.close()


@app.command("unread")
def mail_unread(ctx: typer.Context, ids: list[str] = typer.Argument(...)):
    """Mark messages as unread."""
    client = connect(ctx)
    try:
        _set_keyword(client, ids, "$seen", False)
        output.info(f"[green]✓[/green] Marked {len(ids)} as unread")
    finally:
        client.close()


@app.command("flag")
def mail_flag(ctx: typer.Context, ids: list[str] = typer.Argument(...)):
    """Flag/star messages ($flagged keyword)."""
    client = connect(ctx)
    try:
        _set_keyword(client, ids, "$flagged", True)
        output.info(f"[green]✓[/green] Flagged {len(ids)}")
    finally:
        client.close()


@app.command("unflag")
def mail_unflag(ctx: typer.Context, ids: list[str] = typer.Argument(...)):
    """Remove the flag/star."""
    client = connect(ctx)
    try:
        _set_keyword(client, ids, "$flagged", False)
        output.info(f"[green]✓[/green] Unflagged {len(ids)}")
    finally:
        client.close()


@app.command("move")
def mail_move(
    ctx: typer.Context,
    target: str = typer.Option(..., "--to", "-t", help="Destination mailbox name or role."),
    ids: list[str] = typer.Argument(...),
):
    """Move messages to another mailbox (replaces the current mailboxIds set)."""
    client = connect(ctx)
    try:
        target_id = _resolve_mailbox(client, target)
        update = {i: {"mailboxIds": {target_id: True}} for i in ids}
        client.invoke("Email/set", {"accountId": client.account_id, "update": update})
        output.info(f"[green]✓[/green] Moved {len(ids)} → {target}")
    finally:
        client.close()


@app.command("archive")
def mail_archive(ctx: typer.Context, ids: list[str] = typer.Argument(...)):
    """Archive: move to the mailbox with role=archive (non-destructive)."""
    client = connect(ctx)
    try:
        target_id = _resolve_mailbox(client, "archive")
        update = {i: {"mailboxIds": {target_id: True}} for i in ids}
        client.invoke("Email/set", {"accountId": client.account_id, "update": update})
        output.info(f"[green]✓[/green] Archived {len(ids)}")
    finally:
        client.close()


@app.command("download")
def mail_download(
    ctx: typer.Context,
    email_id: str = typer.Argument(..., metavar="ID"),
    out_dir: str = typer.Option(".", "--out", "-o"),
):
    """Download all attachments from a message to --out (default: cwd)."""
    from pathlib import Path

    client = connect(ctx)
    try:
        payload = client.invoke(
            "Email/get",
            {"accountId": client.account_id, "ids": [email_id], "properties": ["attachments"]},
        )
        items = payload.get("list", [])
        if not items:
            output.err(f"No message with id {email_id!r}")
            raise typer.Exit(1)
        attachments = items[0].get("attachments") or []
        if not attachments:
            output.info("No attachments.")
            return
        out_path = Path(out_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        for a in attachments:
            data = client.download_blob(
                a["blobId"],
                name=a.get("name", "attachment"),
                content_type=a.get("type", "application/octet-stream"),
            )
            target = out_path / (a.get("name") or a["blobId"])
            target.write_bytes(data)
            output.info(f"  ↓ {target} ({len(data)} bytes)")
    finally:
        client.close()

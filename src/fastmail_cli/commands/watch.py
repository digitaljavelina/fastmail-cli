"""Live push: stream JMAP StateChange events as they happen.

JMAP push works over Server-Sent Events. Each event is a `StateChange` payload:
  {"@type": "StateChange", "changed": {"<accountId>": {"Email": "<state>", ...}}}

A change in state means *something* changed in that datatype; you have to call
`Foo/changes` (with the previous state) to learn *what* changed. For a CLI, the
common thing to do is fetch new emails since the last seen state and print them.
"""
from __future__ import annotations

import json
from typing import Callable

import typer

from .. import output
from ..jmap import Client, Invocation, Ref

app = typer.Typer(help="Watch for new mail in real time.", invoke_without_command=True)
connect: Callable[[typer.Context], Client]  # type: ignore[assignment]


@app.callback(invoke_without_command=True)
def watch_root(
    ctx: typer.Context,
    types: str = typer.Option("Email,Mailbox", "--types", help="Comma-separated JMAP datatypes to watch."),
    show_new: bool = typer.Option(True, "--show-new/--no-show-new", help="Fetch and display newly-arrived emails."),
    raw: bool = typer.Option(False, "--raw", help="Print raw StateChange events as JSON."),
):
    """Stream live state changes from Fastmail. Press Ctrl-C to stop."""
    client = connect(ctx)
    try:
        last_email_state: str | None = None
        # Seed the email state so we can compute "what's new since now".
        if show_new and "Email" in types:
            payload = client.invoke(
                "Email/get",
                {"accountId": client.account_id, "ids": [], "properties": ["id"]},
            )
            last_email_state = payload.get("state")

        output.info(f"[cyan]watching[/cyan] {types} — Ctrl-C to stop")

        for event in client.event_source(types=types):
            if raw:
                print(json.dumps(event))
                continue

            # Pull this account's changed-types map out of the StateChange.
            changed = (event.get("changed") or {}).get(client.account_id, {})
            if not changed:
                continue

            for dtype, new_state in changed.items():
                if dtype == "Email" and show_new and last_email_state and new_state != last_email_state:
                    _print_new_emails(client, last_email_state)
                    last_email_state = new_state
                else:
                    output.info(f"[dim]Δ {dtype} → {new_state}[/dim]")
    except KeyboardInterrupt:
        output.info("\n[yellow]stopped[/yellow]")
    finally:
        client.close()


def _print_new_emails(client: Client, since_state: str) -> None:
    """Use Email/changes + Email/get to fetch and display newly-arrived messages."""
    invs = [
        Invocation(
            "Email/changes",
            {"accountId": client.account_id, "sinceState": since_state, "maxChanges": 50},
            "0",
        ),
        Invocation(
            "Email/get",
            {
                "accountId": client.account_id,
                "ids": Ref("0", "/created"),
                "properties": ["id", "from", "subject", "receivedAt", "preview"],
            },
            "1",
        ),
    ]
    try:
        results = client.request(invs)
    except Exception as e:
        output.err(f"changes fetch failed: {e}")
        return

    new = results[1][1].get("list", [])
    for e in new:
        sender = (e.get("from") or [{}])[0]
        sender_str = sender.get("name") or sender.get("email") or "(unknown)"
        subj = e.get("subject") or "(no subject)"
        output.info(f"[green]✉  new[/green]  [bold]{sender_str}[/bold]  {subj}")
        if preview := e.get("preview"):
            output.info(f"        [dim]{preview[:100]}[/dim]")

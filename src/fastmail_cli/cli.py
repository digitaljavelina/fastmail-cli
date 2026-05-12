"""Root Typer app — wires subcommands and global flags."""
from __future__ import annotations

import sys

import typer

from . import output
from .auth import AuthError, current_user, delete_token, load_token, store_token
from .commands import compose, mail, watch
from .jmap import Client


app = typer.Typer(
    name="fastmail",
    help="Command-line interface for Fastmail (JMAP).",
    no_args_is_help=True,
    rich_markup_mode="rich",
)

auth_app = typer.Typer(help="Manage Fastmail API tokens.", no_args_is_help=True)
app.add_typer(auth_app, name="auth")
app.add_typer(mail.app, name="mail")
app.add_typer(mail.mailboxes_app, name="mailboxes")
app.add_typer(compose.app, name="compose")
app.add_typer(compose.identities_app, name="identities")
app.add_typer(compose.drafts_app, name="drafts")
app.add_typer(watch.app, name="watch")


@app.callback()
def main(
    ctx: typer.Context,
    json_out: bool = typer.Option(False, "--json", help="Emit JSON instead of pretty tables."),
    user: str | None = typer.Option(None, "--user", help="Fastmail username (overrides default account)."),
):
    """Set up global state shared by all subcommands."""
    output.configure(force_json=json_out)
    ctx.obj = {"user": user}


def _connect(ctx: typer.Context) -> Client:
    """Resolve credentials, build a connected JMAP client. Used by subcommands."""
    user = (ctx.obj or {}).get("user")
    try:
        username, token = load_token(user)
    except AuthError as e:
        output.err(str(e))
        raise typer.Exit(2)
    client = Client(token)
    try:
        client.connect()
    except Exception as e:
        output.err(f"Failed to connect to Fastmail: {e}")
        raise typer.Exit(1)
    return client


# Make the connector available to subcommand modules without circular imports.
mail.connect = _connect
compose.connect = _connect
watch.connect = _connect


# ---------- auth subcommands ----------

@auth_app.command("login")
def auth_login(
    username: str = typer.Option(..., "--user", "-u", prompt="Fastmail username (e.g. you@fastmail.com)"),
    token: str = typer.Option(..., "--token", "-t", prompt="API token", hide_input=True),
):
    """Store an API token in the macOS Keychain."""
    client = Client(token)
    try:
        session = client.connect()
    except Exception as e:
        output.err(f"Token rejected: {e}")
        raise typer.Exit(1)
    finally:
        client.close()
    store_token(username, token)
    output.info(f"[green]✓[/green] Logged in as [bold]{session.username or username}[/bold]")
    output.info(f"  Account ID: {session.primary_account_id}")


@auth_app.command("logout")
def auth_logout(username: str | None = typer.Option(None, "--user", "-u")):
    """Remove a stored API token."""
    target = username or current_user()
    if not target:
        output.err("No stored credentials.")
        raise typer.Exit(1)
    delete_token(target)
    output.info(f"[green]✓[/green] Logged out [bold]{target}[/bold]")


@auth_app.command("status")
def auth_status(ctx: typer.Context):
    """Show who's logged in and verify the session."""
    client = _connect(ctx)
    try:
        s = client.session
        assert s is not None
        data = {
            "username": s.username,
            "accountId": s.primary_account_id,
            "apiUrl": s.api_url,
            "capabilities": sorted(s.raw.get("capabilities", {}).keys()),
        }
        output.render(
            data,
            table_factory=lambda d: output.table(
                ["Field", "Value"],
                [
                    ("Username", d["username"]),
                    ("Account ID", d["accountId"]),
                    ("API URL", d["apiUrl"]),
                    ("Capabilities", "\n".join(d["capabilities"])),
                ],
                title="Fastmail session",
            ),
        )
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(app())

"""Token storage in macOS Keychain (or any keyring-supported backend).

We store one secret per `username` so multiple Fastmail accounts can coexist.
The `default_user` mechanism lets the CLI work with no flag in single-account
setups (the common case) while still supporting --user explicitly.
"""
from __future__ import annotations

import os

import keyring

SERVICE = "fastmail-cli"
DEFAULT_USER_KEY = "__default_user__"


class AuthError(RuntimeError):
    pass


def store_token(username: str, token: str) -> None:
    keyring.set_password(SERVICE, username, token)
    # Remember the most recently saved user as the default.
    keyring.set_password(SERVICE, DEFAULT_USER_KEY, username)


def load_token(username: str | None = None) -> tuple[str, str]:
    """Return (username, token).

    Resolution order:
      1. Explicit `username` argument.
      2. $FASTMAIL_USER env var.
      3. Stored default (set by the most recent `login`).
    """
    user = username or os.environ.get("FASTMAIL_USER") or keyring.get_password(SERVICE, DEFAULT_USER_KEY)
    if not user:
        raise AuthError("Not logged in. Run `fastmail auth login` first.")

    # Allow $FASTMAIL_TOKEN to override the keychain (useful for CI or one-offs).
    token = os.environ.get("FASTMAIL_TOKEN") or keyring.get_password(SERVICE, user)
    if not token:
        raise AuthError(f"No token stored for {user}. Run `fastmail auth login`.")
    return user, token


def delete_token(username: str) -> None:
    try:
        keyring.delete_password(SERVICE, username)
    except keyring.errors.PasswordDeleteError:
        pass
    # Clear the default pointer if it pointed at this user.
    if keyring.get_password(SERVICE, DEFAULT_USER_KEY) == username:
        try:
            keyring.delete_password(SERVICE, DEFAULT_USER_KEY)
        except keyring.errors.PasswordDeleteError:
            pass


def current_user() -> str | None:
    return os.environ.get("FASTMAIL_USER") or keyring.get_password(SERVICE, DEFAULT_USER_KEY)

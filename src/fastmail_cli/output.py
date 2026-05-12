"""Output helpers: pretty Rich tables on a TTY, raw JSON when piped or --json.

Every command renders via `render(...)`. The mode flag is set once by the root
Typer callback based on `--json` and `sys.stdout.isatty()`.
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from rich.console import Console
from rich.table import Table


@dataclass
class OutputMode:
    json: bool = False


_mode = OutputMode()
_console = Console()
_err_console = Console(stderr=True)


def configure(*, force_json: bool) -> None:
    """Called by the root callback. JSON when --json or output is piped."""
    _mode.json = force_json or not sys.stdout.isatty()


def is_json() -> bool:
    return _mode.json


def err(msg: str) -> None:
    _err_console.print(f"[red]{msg}[/red]")


def info(msg: str) -> None:
    """User-facing status / confirmation messages.

    Routed to stderr so action confirmations ("✓ Sent") survive piping/capture
    without polluting JSON output on stdout.
    """
    _err_console.print(msg)


def render(
    data: Any,
    *,
    table_factory: Callable[[Any], Table] | None = None,
) -> None:
    """Render `data` either as JSON or via the supplied table_factory.

    Commands return raw dicts/lists; the factory builds a Rich Table for TTYs.
    """
    if _mode.json or table_factory is None:
        sys.stdout.write(json.dumps(data, indent=2, default=str))
        sys.stdout.write("\n")
        return
    _console.print(table_factory(data))


def table(columns: Iterable[str], rows: Iterable[Iterable[Any]], *, title: str | None = None) -> Table:
    """Convenience builder for a basic Rich table."""
    t = Table(title=title, header_style="bold cyan", expand=False)
    for col in columns:
        t.add_column(col)
    for row in rows:
        t.add_row(*[str(c) if c is not None else "" for c in row])
    return t

"""Console-script entry point.

Expected, user-facing failures (:class:`~flacdl.errors.FlacdlError`) are rendered as
a single readable line; anything else is left to propagate so that real bugs keep
their traceback.
"""

from __future__ import annotations

import sys

from rich.console import Console

from flacdl.cli import app
from flacdl.errors import FlacdlError

__all__ = ["main"]


def main() -> int:
    """Run the CLI and translate expected errors into exit codes."""
    try:
        app()
    except FlacdlError as exc:
        Console(stderr=True).print(f"[bold red]error:[/] {exc}")
        return 1
    except KeyboardInterrupt:  # pragma: no cover - interactive
        Console(stderr=True).print("[yellow]interrupted[/]")
        return 130
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

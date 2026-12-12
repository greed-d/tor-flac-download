"""Structured logging setup.

Two sinks are supported:

* the console, rendered with Rich (human readable) or as JSON;
* a log file, which is always written as JSON when ``log_json`` is set and as
  ``timestamp level logger: message`` otherwise.

Handlers created here are tagged so that repeated calls (the CLI configures
logging once from defaults and again once the real config is loaded) replace only
*our* handlers and leave anything a caller installed — e.g. pytest's ``caplog`` —
untouched.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from rich.console import Console
from rich.logging import RichHandler

from flacdl.config import LogLevel

__all__ = ["JsonFormatter", "configure_logging", "get_logger"]

_Handler = logging.Handler

# Attributes that every LogRecord always has; anything else came from ``extra=``.
_RESERVED_ATTRS: Final[frozenset[str]] = frozenset(
    vars(logging.LogRecord(name="", level=0, pathname="", lineno=0, msg="", args=(), exc_info=None))
) | {"message", "asctime"}

_CONSOLE_FORMAT: Final = "%(name)s: %(message)s"
_FILE_FORMAT: Final = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"


class JsonFormatter(logging.Formatter):
    """Render each record as a single JSON object, including ``extra=`` fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in vars(record).items():
            if key not in _RESERVED_ATTRS and not key.startswith("_"):
                payload[key] = value
        if record.exc_info is not None:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


def _level_number(level: LogLevel | str | int) -> int:
    if isinstance(level, int):
        return level
    name = level.value if isinstance(level, LogLevel) else str(level)
    resolved = logging.getLevelName(name.upper())
    if not isinstance(resolved, int):
        raise ValueError(f"unknown log level: {level!r}")
    return resolved


def _remove_own_handlers(root: logging.Logger) -> None:
    for handler in list(root.handlers):
        if getattr(handler, "_flacdl_handler", False):
            root.removeHandler(handler)
            handler.close()


def configure_logging(
    level: LogLevel | str | int = LogLevel.INFO,
    *,
    log_file: Path | str | None = None,
    console: bool = True,
    json: bool = False,
    rich_console: Console | None = None,
) -> logging.Logger:
    """Configure and return the root logger.

    A failure to open ``log_file`` (permissions, unmounted disk) downgrades to
    console-only logging with a warning rather than aborting the run — losing debug
    output must not stop a download.
    """
    root = logging.getLogger()
    _remove_own_handlers(root)
    root.setLevel(_level_number(level))

    if console:
        if json:
            console_handler: _Handler = logging.StreamHandler(sys.stderr)
            console_handler.setFormatter(JsonFormatter())
        else:
            console_handler = RichHandler(
                console=rich_console or Console(stderr=True),
                rich_tracebacks=True,
                show_path=False,
                markup=False,
                log_time_format="%H:%M:%S",
            )
            console_handler.setFormatter(logging.Formatter(_CONSOLE_FORMAT))
        console_handler._flacdl_handler = True  # type: ignore[attr-defined]
        root.addHandler(console_handler)

    if log_file is not None:
        target = Path(log_file).expanduser()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            file_handler: _Handler = logging.FileHandler(target, encoding="utf-8")
        except OSError as exc:
            logging.getLogger(__name__).warning("cannot open log file %s: %s", target, exc)
        else:
            file_handler.setFormatter(JsonFormatter() if json else logging.Formatter(_FILE_FORMAT))
            file_handler._flacdl_handler = True  # type: ignore[attr-defined]
            root.addHandler(file_handler)

    logging.captureWarnings(True)
    # Transport libraries log connection retries at WARNING; flacdl already reports
    # those failures with actionable messages, so keep the console readable.
    for noisy in ("urllib3", "requests", "cloudscraper", "qbittorrentapi"):
        logging.getLogger(noisy).setLevel(logging.ERROR)
    return root


def get_logger(name: str) -> logging.Logger:
    """Return a namespaced logger (``get_logger("search")`` -> ``flacdl.search``)."""
    return logging.getLogger(name if name.startswith("flacdl") else f"flacdl.{name}")

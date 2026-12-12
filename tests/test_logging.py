"""Tests for structured logging."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from flacdl.logging_setup import JsonFormatter, configure_logging, get_logger


def flacdl_handlers() -> list[logging.Handler]:
    """Handlers this project installed on the root logger."""
    return [
        handler
        for handler in logging.getLogger().handlers
        if getattr(handler, "_flacdl_handler", False)
    ]


@pytest.fixture(autouse=True)
def _restore_handlers() -> Iterator[None]:
    root = logging.getLogger()
    before = list(root.handlers)
    yield
    for handler in flacdl_handlers():
        root.removeHandler(handler)
        handler.close()
    for handler in before:
        if handler not in root.handlers:
            root.addHandler(handler)


def test_json_formatter_includes_extra_fields() -> None:
    record = logging.LogRecord(
        "flacdl.test", logging.INFO, __file__, 12, "hello %s", ("world",), None
    )
    record.track = "Halo"

    payload = json.loads(JsonFormatter().format(record))

    assert payload["message"] == "hello world"
    assert payload["level"] == "INFO"
    assert payload["logger"] == "flacdl.test"
    assert payload["track"] == "Halo"
    assert "timestamp" in payload
    assert "filename" not in payload  # reserved LogRecord attributes stay out


def test_json_formatter_includes_tracebacks() -> None:
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        record = logging.LogRecord(
            "flacdl.test", logging.ERROR, __file__, 12, "failed", (), __import__("sys").exc_info()
        )

    payload = json.loads(JsonFormatter().format(record))

    assert "RuntimeError: boom" in payload["exception"]


def test_file_logging_writes_json_lines(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "flacdl.log"

    configure_logging("DEBUG", log_file=log_file, console=False, json=True)
    get_logger("demo").info("downloaded", extra={"track": "Halo"})
    for handler in flacdl_handlers():
        handler.flush()

    lines = log_file.read_text(encoding="utf-8").strip().splitlines()
    payload = json.loads(lines[-1])
    assert payload["message"] == "downloaded"
    assert payload["track"] == "Halo"


def test_file_logging_default_format(tmp_path: Path) -> None:
    log_file = tmp_path / "flacdl.log"

    configure_logging("INFO", log_file=log_file, console=False)
    get_logger("demo").warning("careful")
    for handler in flacdl_handlers():
        handler.flush()

    assert "WARNING" in log_file.read_text(encoding="utf-8")
    assert "careful" in log_file.read_text(encoding="utf-8")


def test_console_logging_does_not_duplicate_handlers() -> None:
    configure_logging("INFO")
    first = len(flacdl_handlers())
    configure_logging("DEBUG")

    assert first == 1
    assert len(flacdl_handlers()) == 1


def test_unknown_level_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown log level"):
        configure_logging("LOUD")

    with pytest.raises(ValueError, match="unknown log level"):
        configure_logging("LOUD")


def test_unwritable_log_file_does_not_abort(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="flacdl.logging_setup"):
        configure_logging("INFO", log_file=blocker / "flacdl.log", console=False)

    assert "cannot open log file" in caplog.text
    assert flacdl_handlers() == []  # no file handler, but no crash either


def test_get_logger_namespaces() -> None:
    assert get_logger("search").name == "flacdl.search"
    assert get_logger("flacdl.database").name == "flacdl.database"

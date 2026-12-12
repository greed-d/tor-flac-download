"""Shared request policy for search providers: rate limiting + bounded retries.

Both the 1337x scraper and the Pirate Bay API talk to third-party services that
rate-limit, time out and occasionally return 5xx. The behaviour we want is the
same in both cases: one request at a time, spaced out; retry a few times with
exponential backoff; and if it still fails, raise
:class:`~flacdl.errors.SearchUnavailableError` (a provider-wide outage) rather
than pretending the track has no matches.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TypeVar

from flacdl.errors import SearchUnavailableError

__all__ = ["ThrottledCaller"]

T = TypeVar("T")


class ThrottledCaller:
    """Serialise calls, space them out, and retry failures with backoff."""

    def __init__(
        self,
        *,
        request_delay: float,
        max_retries: int,
        label: str,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        backoff_base: float | None = None,
        max_backoff: float = 8.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self._request_delay = max(0.0, request_delay)
        self._max_retries = max(0, max_retries)
        self._label = label
        self._sleep = sleep
        self._clock = clock
        self._backoff_base = max(0.5, request_delay) if backoff_base is None else backoff_base
        self._max_backoff = max_backoff
        self._logger = logger or logging.getLogger("flacdl.search.retry")
        self._last_request: float | None = None

    def throttle(self) -> None:
        """Sleep just enough that requests stay ``request_delay`` apart."""
        if self._last_request is not None:
            remaining = self._request_delay - (self._clock() - self._last_request)
            if remaining > 0:
                self._sleep(remaining)
        self._last_request = self._clock()

    def call(self, action: str, func: Callable[[], T]) -> T:
        """Run ``func`` under the request policy, raising on exhaustion."""
        attempts = self._max_retries + 1
        last_error: Exception | None = None
        for attempt in range(attempts):
            self.throttle()
            try:
                return func()
            except Exception as exc:
                last_error = exc
                self._logger.warning(
                    "%s %s failed (attempt %d/%d): %s",
                    self._label,
                    action,
                    attempt + 1,
                    attempts,
                    exc,
                )
                if attempt + 1 < attempts:
                    self._sleep(min(self._backoff_base * (2**attempt), self._max_backoff))
        raise SearchUnavailableError(
            f"{self._label} {action} failed after {attempts} attempt(s): {last_error}"
        ) from last_error

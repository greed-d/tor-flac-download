"""1337x search provider built on the ``1337x`` (``py1337x``) package.

The package is a thin scraper: it can be blocked, rate-limited or return an empty
page, and it raises plain ``requests`` errors. This wrapper adds the behaviour the
application needs:

* one request at a time, spaced by ``search.request_delay`` (rate limiting);
* bounded retries with exponential backoff;
* conversion of the package's string-typed rows into typed domain objects;
* a network timeout on every request;
* magnet resolution decoupled from searching, so we only pay for detail pages for
  the listing we actually select.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Sequence
from typing import Any, ClassVar, Protocol, cast

import py1337x
from py1337x.types import category as category_constants
from py1337x.types import sort as sort_constants

from flacdl.config import SearchConfig
from flacdl.errors import SearchError, SearchUnavailableError
from flacdl.models import TorrentResult
from flacdl.search.retry import ThrottledCaller

__all__ = ["X1337Provider", "parse_size"]

logger = logging.getLogger("flacdl.search.x1337")


_SIZE = re.compile(r"(?P<value>\d+(?:[.,]\d+)?)\s*(?P<unit>[KMGTP]?i?B)\b", re.IGNORECASE)
_UNIT_FACTORS: dict[str, int] = {
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "tb": 1000**4,
    "pb": 1000**5,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
    "pib": 1024**5,
}


#: Only the fields this module reads from a ``py1337x`` result row.
class _Client(Protocol):
    def search(self, query: str, **kwargs: Any) -> Any: ...

    def info(self, *, torrent_id: str) -> Any: ...


def parse_size(text: str | None) -> int | None:
    """Convert a 1337x size string (``"1.4 GB"``) to bytes."""
    if not text:
        return None
    match = _SIZE.search(text)
    if match is None:
        return None
    value = float(match.group("value").replace(",", "."))
    unit = match.group("unit").lower()
    factor = _UNIT_FACTORS.get(unit)
    if factor is None:
        return None
    return int(value * factor)


def _text(value: object) -> str:
    return "" if value is None else str(value).strip()


def _int(value: object) -> int:
    """Parse the peer counts 1337x renders as strings (``"1,234"``)."""
    digits = re.sub(r"[^\d]", "", _text(value))
    return int(digits) if digits else 0


class X1337Provider:
    """Search provider backed by https://1337x.to."""

    name: ClassVar[str] = "1337x"

    def __init__(
        self,
        *,
        timeout: float = 30.0,
        request_delay: float = 1.5,
        max_retries: int = 3,
        category: str = "music",
        client: _Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        backoff_base: float | None = None,
        max_backoff: float = 8.0,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self._timeout = timeout
        self._request_delay = max(0.0, request_delay)
        self._max_retries = max(0, max_retries)
        self._category = self._resolve_category(category)
        self._client = client
        self._caller = ThrottledCaller(
            request_delay=request_delay,
            max_retries=max_retries,
            label="1337x",
            sleep=sleep,
            clock=clock,
            backoff_base=backoff_base,
            max_backoff=max_backoff,
            logger=logger,
        )
        #: Set once 1337x answers with an anti-bot challenge, so later tracks in the
        #: same run fail fast instead of hammering the site.
        self._blocked = False

    # -- construction -----------------------------------------------------------------
    @classmethod
    def from_config(cls, config: SearchConfig) -> X1337Provider:
        """Build a provider from ``[search]`` configuration."""
        return cls(
            timeout=config.search_timeout,
            request_delay=config.request_delay,
            max_retries=config.max_retries,
            category=config.category,
        )

    @staticmethod
    def _resolve_category(name: str) -> str:
        value = name.strip().lower()
        known = getattr(category_constants, value.upper(), None)
        if not isinstance(known, str):
            raise ValueError(f"unknown 1337x category: {name!r}")
        return known

    def _py1337x(self) -> _Client:
        if self._client is None:
            self._client = cast(
                _Client,
                py1337x.Py1337x(requests_kwargs={"timeout": self._timeout}),
            )
        return self._client

    # -- provider interface -----------------------------------------------------------
    def search(self, query: str, *, limit: int = 20) -> Sequence[TorrentResult]:
        """Search the music category, newest/seeded first."""
        text = " ".join(query.split())
        if not text:
            return []
        if limit < 1:
            raise ValueError("limit must be at least 1")
        if self._blocked:
            raise SearchUnavailableError(
                "1337x is blocking automated requests (anti-bot challenge); "
                "search is unavailable in this run"
            )

        def fetch() -> Any:
            return self._py1337x().search(
                text,
                category=self._category,
                sort_by=sort_constants.SEEDERS,
            )

        page = self._caller.call(f"search {text!r}", fetch)
        items = getattr(page, "items", None) or []
        if not items:
            # The package hides HTTP failures: a Cloudflare challenge looks exactly
            # like an empty result page. Verify before telling the user "not found".
            self._assert_not_blocked(text)
        results = [self._convert(item) for item in items[:limit]]
        logger.debug("1337x search %r returned %d result(s)", text, len(results))
        return results

    def _assert_not_blocked(self, query: str) -> None:
        """Raise a clear error when 1337x served an anti-bot challenge page."""
        if self._blocked:
            raise SearchUnavailableError(
                "1337x is blocking automated requests (anti-bot challenge); "
                "search is unavailable in this run"
            )

        client = self._py1337x()
        session = getattr(client, "requests", None)
        builder = getattr(client, "url_builder", None)
        if session is None or builder is None:  # injected test client: no probing
            return

        url = builder.build_search_url(
            builder.sanitize_query(query),
            1,
            builder.sanitize_category(self._category),
            sort_constants.SEEDERS,
            "desc",
        )
        self._caller.throttle()
        try:
            response = session.get(url, **getattr(client, "requests_kwargs", {}))
        except Exception as exc:
            raise SearchUnavailableError(
                f"1337x is unreachable while verifying empty results: {exc}"
            ) from exc

        status = int(getattr(response, "status_code", 200))
        body = str(getattr(response, "text", "") or "").lower()
        challenged = any(
            marker in body
            for marker in ("just a moment", "cf-chl", "captcha", "attention required")
        )
        if status in (403, 429, 503) or challenged:
            self._blocked = True
            logger.error("1337x returned HTTP %d (%s)", status, "challenge" if challenged else "")
            raise SearchUnavailableError(
                f"1337x is blocking automated requests (HTTP {status}"
                f"{', anti-bot challenge' if challenged else ''}); "
                "retry later or use a different network"
            )

    def resolve_magnet(self, result: TorrentResult) -> str:
        """Return the magnet URI for ``result`` (one extra request)."""
        if result.magnet_link and result.magnet_link.startswith("magnet:?"):
            return result.magnet_link

        def fetch() -> Any:
            return self._py1337x().info(torrent_id=result.torrent_id)

        info = self._caller.call(f"info for {result.torrent_id}", fetch)
        magnet = _text(getattr(info, "magnet_link", ""))
        if not magnet.startswith("magnet:?"):
            raise SearchError(
                f"1337x returned no usable magnet link for {result.name!r} "
                f"(torrent id {result.torrent_id}); the site may be blocking automated requests"
            )
        return magnet

    @staticmethod
    def _convert(item: Any) -> TorrentResult:
        size = _text(getattr(item, "size", "")) or None
        return TorrentResult(
            name=_text(getattr(item, "name", "")),
            torrent_id=_text(getattr(item, "torrent_id", "")),
            seeders=_int(getattr(item, "seeders", 0)),
            leechers=_int(getattr(item, "leechers", 0)),
            size=size,
            size_bytes=parse_size(size),
            uploader=_text(getattr(item, "uploader", "")) or None,
            url=_text(getattr(item, "url", "")) or None,
            source="1337x",
            raw={"time": _text(getattr(item, "time", ""))},
        )

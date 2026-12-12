"""The Pirate Bay provider, using TPB's public JSON API (``apibay.org``).

Why this one as the fallback: it is an official, documented JSON endpoint — no
scraping, no browser challenge to defeat — and it exposes a dedicated FLAC audio
category. Magnet links are derived from the returned info hash, so resolving one
costs no extra request.

The API returns at most ~100 rows per query and uses a placeholder row (``id=0``)
for "no results", both of which are normalised away here.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Sequence
from functools import partial
from typing import Any, ClassVar
from urllib.parse import quote, quote_plus

import requests

from flacdl.config import SearchConfig
from flacdl.errors import SearchError
from flacdl.models import TorrentResult
from flacdl.search.retry import ThrottledCaller

__all__ = ["PirateBayProvider", "build_magnet", "human_size"]

logger = logging.getLogger("flacdl.search.piratebay")

API_URL = "https://apibay.org/q.php"

#: TPB audio categories worth querying: FLAC first, then all audio.
DEFAULT_CATEGORIES: tuple[str, ...] = ("104", "100")

#: Public trackers added to magnets so a client can find peers without DHT.
TRACKERS: tuple[str, ...] = (
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
    "udp://exodus.desync.com:6969/announce",
)

_INFO_HASH = re.compile(r"^[0-9a-f]{40}$")
_USER_AGENT = "flacdl/0.1 (+https://github.com/example/flacdl)"
_NO_RESULTS = "no results returned"


def human_size(size: int | None) -> str | None:
    """Render a byte count for display (``11942302`` -> ``"11.9 MB"``)."""
    if not size or size < 0:
        return None
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1000
    return f"{value:.1f} TB"  # pragma: no cover - loop always returns


def build_magnet(info_hash: str, name: str) -> str:
    """Build a magnet URI from a TPB info hash and display name."""
    trackers = "".join(f"&tr={quote(tracker, safe='')}" for tracker in TRACKERS)
    return f"magnet:?xt=urn:btih:{info_hash}&dn={quote_plus(name)}{trackers}"


def _as_int(value: object) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


class PirateBayProvider:
    """Search provider backed by TPB's JSON API."""

    name: ClassVar[str] = "thepiratebay"

    def __init__(
        self,
        *,
        api_url: str = API_URL,
        timeout: float = 30.0,
        request_delay: float = 1.5,
        max_retries: int = 3,
        categories: Sequence[str] = DEFAULT_CATEGORIES,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        backoff_base: float | None = None,
        user_agent: str = _USER_AGENT,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self._api_url = api_url
        self._timeout = timeout
        self._categories = tuple(str(category) for category in categories)
        self._session = session
        self._user_agent = user_agent
        self._request_delay = max(0.0, request_delay)
        self._max_retries = max(0, max_retries)
        self._caller = ThrottledCaller(
            request_delay=request_delay,
            max_retries=max_retries,
            label="thepiratebay",
            sleep=sleep,
            clock=clock,
            backoff_base=backoff_base,
            logger=logger,
        )

    @classmethod
    def from_config(cls, config: SearchConfig) -> PirateBayProvider:
        """Build a provider from ``[search]`` configuration."""
        return cls(
            timeout=config.search_timeout,
            request_delay=config.request_delay,
            max_retries=config.max_retries,
        )

    # -- provider interface -----------------------------------------------------------
    def search(self, query: str, *, limit: int = 20) -> Sequence[TorrentResult]:
        """Search the FLAC and general audio categories, seeded first."""
        text = " ".join(query.split())
        if not text:
            return []
        if limit < 1:
            raise ValueError("limit must be at least 1")

        merged: dict[tuple[str, str], TorrentResult] = {}
        for category in self._categories:
            payload = self._caller.call(
                f"search {text!r} (category {category})",
                partial(self._fetch, text, category),
            )
            for item in payload:
                result = self._convert(item)
                if result is not None:
                    merged.setdefault(result.key, result)

        results = sorted(merged.values(), key=lambda item: (-item.seeders, item.name.casefold()))
        logger.debug("thepiratebay search %r returned %d result(s)", text, len(results))
        return results[:limit]

    def resolve_magnet(self, result: TorrentResult) -> str:
        """TPB magnets need no detail request; the info hash is the torrent id."""
        if result.magnet_link and result.magnet_link.startswith("magnet:?"):
            return result.magnet_link
        if not _INFO_HASH.match(result.torrent_id.lower()):
            raise SearchError(f"thepiratebay result has no usable info hash: {result.torrent_id!r}")
        return build_magnet(result.torrent_id.lower(), result.name)

    # -- internals --------------------------------------------------------------------
    def _http(self) -> requests.Session:
        if self._session is None:
            self._session = requests.Session()
            self._session.headers.update({"User-Agent": self._user_agent})
        return self._session

    def _fetch(self, text: str, category: str) -> list[Any]:
        response = self._http().get(
            self._api_url,
            params={"q": text, "cat": category},
            timeout=self._timeout,
        )
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code} from {self._api_url}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(f"invalid JSON from {self._api_url}: {exc}") from exc
        if not isinstance(payload, list):
            raise RuntimeError(
                f"unexpected response from {self._api_url}: {type(payload).__name__}"
            )
        return payload

    @staticmethod
    def _convert(item: object) -> TorrentResult | None:
        if not isinstance(item, dict):
            return None
        info_hash = str(item.get("info_hash") or "").strip().lower()
        if not _INFO_HASH.match(info_hash):
            return None  # also drops the "No results returned" placeholder row
        name = str(item.get("name") or "").strip()
        if not name or name.casefold() == _NO_RESULTS:
            return None
        size_bytes = _as_int(item.get("size")) or None
        return TorrentResult(
            name=name,
            torrent_id=info_hash,
            seeders=_as_int(item.get("seeders")),
            leechers=_as_int(item.get("leechers")),
            size=human_size(size_bytes),
            size_bytes=size_bytes,
            uploader=str(item.get("username") or "").strip() or None,
            source="thepiratebay",
            raw={
                "id": item.get("id"),
                "category": item.get("category"),
                "status": item.get("status"),
            },
        )

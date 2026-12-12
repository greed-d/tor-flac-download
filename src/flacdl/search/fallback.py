"""Provider fallback chain.

Tries each provider in order and moves to the next one only when a provider is
*unavailable* (blocked, unreachable, out of retries). A provider that answers with
zero results is considered authoritative: falling through to another site would
add noise without improving the match.

Magnet resolution is routed back to the provider that produced the result (its
``source`` field), so results from different sites never get mixed up.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import ClassVar

from flacdl.errors import SearchUnavailableError
from flacdl.models import TorrentResult
from flacdl.search.base import SearchProvider

__all__ = ["FallbackSearchProvider"]

logger = logging.getLogger("flacdl.search.fallback")


class FallbackSearchProvider:
    """Search providers one after another when one is blocked or down."""

    name: ClassVar[str] = "fallback"

    def __init__(self, providers: Sequence[SearchProvider]) -> None:
        if not providers:
            raise ValueError("at least one search provider is required")
        self._providers = tuple(providers)
        #: Providers that failed in this run are not asked again: a blocked site
        #: stays blocked for minutes, and retrying it per track only adds noise.
        self._unavailable: set[str] = set()

    @property
    def providers(self) -> tuple[SearchProvider, ...]:
        return self._providers

    def search(self, query: str, *, limit: int = 20) -> Sequence[TorrentResult]:
        failures: list[str] = []
        for provider in self._providers:
            if provider.name in self._unavailable:
                continue
            try:
                return provider.search(query, limit=limit)
            except SearchUnavailableError as exc:
                self._unavailable.add(provider.name)
                failures.append(f"{provider.name}: {exc}")
                logger.warning(
                    "search provider %s is unavailable; not using it again this run: %s",
                    provider.name,
                    exc,
                )
        if not failures:
            failures = [
                f"{provider.name}: skipped (unavailable earlier in this run)"
                for provider in self._providers
            ]
        raise SearchUnavailableError("all search providers are unavailable: " + "; ".join(failures))

    def resolve_magnet(self, result: TorrentResult) -> str:
        for provider in self._providers:
            if provider.name == result.source:
                return provider.resolve_magnet(result)
        logger.warning(
            "no provider claims result source %r; using %s",
            result.source,
            self._providers[0].name,
        )
        return self._providers[0].resolve_magnet(result)

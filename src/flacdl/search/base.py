"""Search provider interface.

Search providers are intentionally dumb: they turn a text query into a list of
:class:`~flacdl.models.TorrentResult` objects and resolve a magnet link on demand.
All scoring, filtering and album/track decisions live in :mod:`flacdl.search.matcher`
and :mod:`flacdl.search.engine`, so a new provider only has to implement this
protocol.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import ClassVar, Protocol, runtime_checkable

from flacdl.models import TorrentResult

__all__ = ["SearchProvider"]


@runtime_checkable
class SearchProvider(Protocol):
    """Structural interface implemented by every torrent search provider."""

    name: ClassVar[str]

    def search(self, query: str, *, limit: int) -> Sequence[TorrentResult]:
        """Return at most ``limit`` listings matching ``query``."""
        ...

    def resolve_magnet(self, result: TorrentResult) -> str:
        """Return a magnet URI for ``result``, fetching detail data if needed."""
        ...

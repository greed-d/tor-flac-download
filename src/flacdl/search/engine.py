"""Search orchestration.

Ties a provider to the matcher:

1. search for the individual track (``artist title``);
2. if nothing acceptable is found and album fallback is enabled, search for the
   album (``album artist album``) and re-evaluate the combined candidate pool;
3. de-duplicate listings that appear in several queries;
4. isolate per-track failures so one unsearchable track never stops a playlist.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from typing import Literal

from flacdl.config import MatchingConfig, SearchConfig
from flacdl.errors import SearchError, SearchUnavailableError
from flacdl.models import TorrentResult, Track
from flacdl.search.base import SearchProvider
from flacdl.search.matcher import MatchDecision, MatchOptions, decide

__all__ = ["SearchEngine", "SearchQuery"]

logger = logging.getLogger("flacdl.search.engine")


@dataclass(frozen=True, slots=True)
class SearchQuery:
    """A query and why it is being issued."""

    text: str
    scope: Literal["track", "album"]


class SearchEngine:
    """Search a provider and decide which torrent (if any) to download."""

    def __init__(
        self,
        provider: SearchProvider,
        *,
        search: SearchConfig,
        matching: MatchingConfig,
    ) -> None:
        self._provider = provider
        self._search = search
        self._options = MatchOptions(
            weights=dict(matching.weights.model_dump()),
            min_match_score=search.min_match_score,
            min_seeders=search.min_seeders,
            prefer_flac=search.prefer_flac,
            allow_album_downloads=matching.allow_album_downloads,
            prefer_individual_tracks=matching.prefer_individual_tracks,
        )

    @property
    def provider(self) -> SearchProvider:
        return self._provider

    @property
    def options(self) -> MatchOptions:
        return self._options

    def queries_for(self, track: Track) -> tuple[SearchQuery, ...]:
        """Build the queries to try for ``track``, most specific first."""
        queries: list[SearchQuery] = [
            SearchQuery(text=f"{track.primary_artist} {track.title}".strip(), scope="track")
        ]
        if self._search.allow_album_search and self._options.allow_album_downloads and track.album:
            album_artist = track.album_artist or track.primary_artist
            album_query = f"{album_artist} {track.album}".strip()
            if album_query.casefold() != queries[0].text.casefold():
                queries.append(SearchQuery(text=album_query, scope="album"))
        return tuple(queries)

    def search_track(self, track: Track) -> MatchDecision:
        """Find the best torrent for one track, falling back to its album."""
        queries = self.queries_for(track)
        results: list[TorrentResult] = []
        executed: list[str] = []
        decision = MatchDecision(track=track, reason="no search results")

        for query in queries:
            executed.append(query.text)
            logger.debug("searching %r (%s) for %s", query.text, query.scope, track.label)
            results.extend(self._provider.search(query.text, limit=self._search.max_results))
            decision = decide(track, results, options=self._options)
            if decision.accepted:
                break  # an acceptable track release exists; no album detour needed

        decision = replace(decision, queries=tuple(executed))
        if decision.accepted and decision.best is not None:
            logger.info(
                "matched %s -> %r (%.1f, %s, %d seeders)",
                track.label,
                decision.best.result.name,
                decision.best.score,
                decision.best.release_kind,
                decision.best.result.seeders,
            )
        else:
            logger.info("no acceptable release for %s: %s", track.label, decision.reason)
        return decision

    def search_playlist(self, tracks: Iterable[Track]) -> Iterator[MatchDecision]:
        """Search a whole playlist.

        A failure for one track becomes an error decision and the playlist
        continues. A provider-wide failure (blocked, unreachable) is re-raised
        instead, because continuing would only repeat the same error for every
        remaining track.
        """
        for track in tracks:
            try:
                yield self.search_track(track)
            except SearchUnavailableError:
                raise
            except SearchError as exc:
                logger.error("search failed for %s: %s", track.label, exc)
                yield MatchDecision(track=track, reason=f"search failed: {exc}", error=True)

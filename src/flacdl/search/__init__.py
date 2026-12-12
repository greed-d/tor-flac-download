"""Torrent discovery and matching."""

from __future__ import annotations

from flacdl.search.base import SearchProvider
from flacdl.search.engine import SearchEngine, SearchQuery
from flacdl.search.fallback import FallbackSearchProvider
from flacdl.search.matcher import (
    AudioFormat,
    MatchDecision,
    MatchOptions,
    ReleaseKind,
    ScoreBreakdown,
    ScoredTorrent,
    decide,
    score_torrent,
)
from flacdl.search.piratebay import PirateBayProvider
from flacdl.search.providers import build_provider, build_providers
from flacdl.search.x1337 import X1337Provider, parse_size

__all__ = [
    "AudioFormat",
    "FallbackSearchProvider",
    "MatchDecision",
    "MatchOptions",
    "PirateBayProvider",
    "ReleaseKind",
    "ScoreBreakdown",
    "ScoredTorrent",
    "SearchEngine",
    "SearchProvider",
    "SearchQuery",
    "X1337Provider",
    "build_provider",
    "build_providers",
    "decide",
    "parse_size",
    "score_torrent",
]

"""Tests for the search-provider fallback chain."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from conftest import FakeSearchProvider
from flacdl.errors import SearchUnavailableError
from flacdl.models import TorrentResult
from flacdl.search.fallback import FallbackSearchProvider

RESULT = TorrentResult(name="Album [FLAC]", torrent_id="x", seeders=5, source="first")


class NamedProvider(FakeSearchProvider):
    """Fake provider with a custom name and source tag."""

    def __init__(self, name: str, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.name = name  # type: ignore[misc]

    def search(self, query: str, *, limit: int) -> Sequence[TorrentResult]:
        results = super().search(query, limit=limit)
        return [
            TorrentResult(name=r.name, torrent_id=r.torrent_id, seeders=r.seeders, source=self.name)
            for r in results
        ]


def test_uses_the_first_available_provider() -> None:
    first = NamedProvider("first", responses={"q": [RESULT]})
    second = NamedProvider("second", responses={"q": [RESULT]})
    chain = FallbackSearchProvider([first, second])

    results = chain.search("q", limit=5)

    assert results[0].source == "first"
    assert second.calls == []


def test_falls_back_when_a_provider_is_blocked() -> None:
    first = NamedProvider("first", fail_with=SearchUnavailableError("blocked"))
    second = NamedProvider("second", responses={"q": [RESULT]})
    chain = FallbackSearchProvider([first, second])

    results = chain.search("q", limit=5)

    assert results[0].source == "second"


def test_empty_results_do_not_trigger_a_fallback() -> None:
    # "This site has no such release" is a real answer; asking another site adds
    # noise without improving the match.
    first = NamedProvider("first")
    second = NamedProvider("second", responses={"q": [RESULT]})
    chain = FallbackSearchProvider([first, second])

    assert chain.search("q", limit=5) == []
    assert second.calls == []


def test_all_providers_unavailable_is_reported() -> None:
    chain = FallbackSearchProvider(
        [
            NamedProvider("first", fail_with=SearchUnavailableError("blocked")),
            NamedProvider("second", fail_with=SearchUnavailableError("down")),
        ]
    )

    with pytest.raises(SearchUnavailableError) as excinfo:
        chain.search("q", limit=5)

    message = str(excinfo.value)
    assert "first: blocked" in message
    assert "second: down" in message


def test_magnet_resolution_is_routed_by_source() -> None:
    first = NamedProvider("first", responses={"q": [RESULT]})
    second = NamedProvider("second", responses={"q": [RESULT]})
    chain = FallbackSearchProvider([first, second])
    result = TorrentResult(name="x", torrent_id="1", source="second")

    assert chain.resolve_magnet(result) == "magnet:?xt=urn:btih:fake"


def test_a_blocked_provider_is_not_retried_in_the_same_run() -> None:
    first = NamedProvider("first", fail_with=SearchUnavailableError("blocked"))
    second = NamedProvider("second", responses={"q": [RESULT]})
    chain = FallbackSearchProvider([first, second])

    chain.search("q", limit=5)
    calls_after_first = len(first.calls)
    chain.search("q", limit=5)

    assert calls_after_first == 1
    assert len(first.calls) == 1  # not asked again
    assert len(second.calls) == 2


def test_all_providers_already_skipped_is_reported() -> None:
    chain = FallbackSearchProvider(
        [NamedProvider("first", fail_with=SearchUnavailableError("blocked"))]
    )

    with pytest.raises(SearchUnavailableError):
        chain.search("q", limit=5)
    with pytest.raises(SearchUnavailableError, match="skipped"):
        chain.search("q", limit=5)


def test_unknown_source_uses_the_first_provider() -> None:
    chain = FallbackSearchProvider([NamedProvider("first")])
    result = TorrentResult(name="x", torrent_id="1", source="mystery")

    assert chain.resolve_magnet(result) == "magnet:?xt=urn:btih:fake"


def test_requires_at_least_one_provider() -> None:
    with pytest.raises(ValueError, match="at least one"):
        FallbackSearchProvider([])

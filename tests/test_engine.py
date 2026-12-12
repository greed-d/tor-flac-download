"""Tests for search orchestration (query construction, album fallback, isolation)."""

from __future__ import annotations

import pytest

from conftest import FakeSearchProvider
from flacdl.config import MatchingConfig, SearchConfig
from flacdl.errors import SearchError, SearchUnavailableError
from flacdl.models import TorrentResult, Track
from flacdl.search.engine import SearchEngine

TRACK = Track(
    title="Halo",
    artists=("Beyoncé",),
    album="I Am... Sasha Fierce",
    release_year=2008,
)

ALBUM = TorrentResult(
    name="Beyonce - I Am... Sasha Fierce (2008) [FLAC]",
    torrent_id="album",
    seeders=50,
)
SINGLE = TorrentResult(
    name="Beyonce - Halo [FLAC] [Single]",
    torrent_id="single",
    seeders=20,
)
MP3 = TorrentResult(name="Beyonce - Halo [MP3 320]", torrent_id="mp3", seeders=9)


def engine(provider: FakeSearchProvider, **search_kwargs: object) -> SearchEngine:
    return SearchEngine(provider, search=SearchConfig(**search_kwargs), matching=MatchingConfig())


def test_queries_use_primary_artist_and_title() -> None:
    queries = engine(FakeSearchProvider()).queries_for(TRACK)

    assert queries[0].text == "Beyoncé Halo"
    assert queries[0].scope == "track"
    assert queries[1].text == "Beyoncé I Am... Sasha Fierce"
    assert queries[1].scope == "album"


def test_album_query_uses_album_artist_when_present() -> None:
    track = Track(title="Song", artists=("Featured",), album="Album", album_artist="Main")

    queries = engine(FakeSearchProvider()).queries_for(track)

    assert queries[1].text == "Main Album"


def test_album_query_can_be_disabled() -> None:
    assert len(engine(FakeSearchProvider(), allow_album_search=False).queries_for(TRACK)) == 1

    no_albums = SearchEngine(
        FakeSearchProvider(),
        search=SearchConfig(),
        matching=MatchingConfig(allow_album_downloads=False),
    )
    assert len(no_albums.queries_for(TRACK)) == 1


def test_track_without_album_has_one_query() -> None:
    track = Track(title="Song", artists=("Artist",))

    assert len(engine(FakeSearchProvider()).queries_for(track)) == 1


def test_individual_track_short_circuits_album_search() -> None:
    provider = FakeSearchProvider({"Beyoncé Halo": [SINGLE]})

    decision = engine(provider).search_track(TRACK)

    assert decision.accepted
    assert decision.best is not None
    assert decision.best.result.torrent_id == "single"
    assert provider.calls == [("Beyoncé Halo", 20)]
    assert decision.queries == ("Beyoncé Halo",)


def test_album_fallback_when_no_track_release_is_acceptable() -> None:
    provider = FakeSearchProvider(
        {
            "Beyoncé Halo": [MP3],
            "Beyoncé I Am... Sasha Fierce": [ALBUM],
        }
    )

    decision = engine(provider).search_track(TRACK)

    assert decision.accepted
    assert decision.best is not None
    assert decision.best.result.torrent_id == "album"
    assert len(provider.calls) == 2
    assert decision.queries == ("Beyoncé Halo", "Beyoncé I Am... Sasha Fierce")


def test_results_from_both_queries_are_combined_and_deduplicated() -> None:
    provider = FakeSearchProvider(
        {
            "Beyoncé Halo": [MP3],
            "Beyoncé I Am... Sasha Fierce": [MP3, SINGLE, ALBUM],
        }
    )

    decision = engine(provider).search_track(TRACK)

    assert decision.accepted
    ids = [candidate.result.torrent_id for candidate in decision.candidates]
    assert ids.count("mp3") == 1
    assert {"single", "album"} <= set(ids)


def test_unmatched_track_is_unavailable_with_a_reason() -> None:
    decision = engine(FakeSearchProvider()).search_track(TRACK)

    assert not decision.accepted
    assert decision.reason == "no search results"


def test_provider_failures_do_not_stop_the_playlist() -> None:
    track = Track(title="Song", artists=("Artist",))
    subject = engine(FakeSearchProvider(fail_with=SearchError("1337x is down")))

    decisions = list(subject.search_playlist([TRACK, track]))

    assert len(decisions) == 2
    assert not any(decision.accepted for decision in decisions)
    assert all(decision.error for decision in decisions)
    assert all("search failed" in decision.reason for decision in decisions)


def test_provider_wide_failure_aborts_the_run() -> None:
    # A blocked/unreachable provider is not a per-track problem: stop instead of
    # marking every remaining track failed.
    track = Track(title="Song", artists=("Artist",))
    subject = engine(FakeSearchProvider(fail_with=SearchUnavailableError("blocked")))

    with pytest.raises(SearchUnavailableError, match="blocked"):
        list(subject.search_playlist([TRACK, track]))


def test_options_are_built_from_configuration() -> None:
    subject = SearchEngine(
        FakeSearchProvider(),
        search=SearchConfig(min_match_score=88.0, min_seeders=5, prefer_flac=False),
        matching=MatchingConfig(
            allow_album_downloads=False,
            prefer_individual_tracks=False,
            duration_tolerance_seconds=9,
        ),
    )

    options = subject.options
    assert options.min_match_score == 88.0
    assert options.min_seeders == 5
    assert options.prefer_flac is False
    assert options.allow_album_downloads is False
    assert options.prefer_individual_tracks is False
    assert options.weights["title"] == 35.0


def test_playlist_is_searched_in_order() -> None:
    tracks = [
        Track(title="Halo", artists=("Beyoncé",)),
        Track(title="Happy", artists=("Pharrell Williams",)),
    ]
    provider = FakeSearchProvider({"Beyoncé Halo": [SINGLE]})

    decisions = list(engine(provider).search_playlist(tracks))

    assert [decision.track.title for decision in decisions] == ["Halo", "Happy"]
    assert [call[0] for call in provider.calls] == ["Beyoncé Halo", "Pharrell Williams Happy"]

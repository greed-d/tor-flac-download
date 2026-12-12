"""Tests for torrent scoring and selection."""

from __future__ import annotations

import pytest

from flacdl.config import WeightsConfig
from flacdl.models import TorrentResult, Track
from flacdl.search.matcher import (
    DEFAULT_WEIGHTS,
    AudioFormat,
    MatchOptions,
    ReleaseKind,
    contains_phrase,
    decide,
    detect_audio_format,
    extract_years,
    rank_candidates,
    score_torrent,
    similarity,
)

TRACK = Track(
    title="Halo",
    artists=("Beyoncé",),
    album="I Am... Sasha Fierce",
    release_year=2008,
    duration_seconds=261.0,
)

ALBUM = TorrentResult(
    name="Beyonce - I Am... Sasha Fierce (2008) [FLAC]",
    torrent_id="album1",
    seeders=40,
    size="320 MB",
)
SINGLE = TorrentResult(
    name="Beyonce - Halo [FLAC] [Single]",
    torrent_id="single1",
    seeders=3,
)


def torrent(name: str, *, torrent_id: str | None = None, seeders: int = 10) -> TorrentResult:
    return TorrentResult(
        name=name, torrent_id=torrent_id or name[:24], seeders=seeders, size="100 MB"
    )


def test_default_weights_match_configuration() -> None:
    assert WeightsConfig().model_dump() == dict(DEFAULT_WEIGHTS)


def test_config_weights_are_used_by_the_engine() -> None:
    # Guards against the scorer silently ignoring user-tuned weights.
    options = MatchOptions(
        weights={
            "title": 1.0,
            "artist": 0.0,
            "album": 0.0,
            "format": 0.0,
            "year": 0.0,
            "seeders": 0.0,
            "contains_track": 0.0,
        }
    )
    scored = score_torrent(TRACK, ALBUM, options=options)

    # Album evidence gives the title signal 0.8, so a title-only weight scores 80.
    assert scored.score == pytest.approx(80.0)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Beyonce - Halo [FLAC]", AudioFormat.FLAC),
        ("Album (2008) [FLAC 24bit]", AudioFormat.FLAC),
        ("Album [Lossless]", AudioFormat.OTHER_LOSSLESS),
        ("Album [WAV]", AudioFormat.OTHER_LOSSLESS),
        ("Album [MP3 320]", AudioFormat.LOSSY),
        ("Album [320kbps]", AudioFormat.LOSSY),
        ("Beyonce - Halo", AudioFormat.UNKNOWN),
    ],
)
def test_detect_audio_format(name: str, expected: AudioFormat) -> None:
    assert detect_audio_format(name) is expected


def test_lossless_flag() -> None:
    assert AudioFormat.FLAC.is_lossless
    assert AudioFormat.OTHER_LOSSLESS.is_lossless
    assert not AudioFormat.LOSSY.is_lossless
    assert not AudioFormat.UNKNOWN.is_lossless


def test_extract_years() -> None:
    assert extract_years("Album (1987) [2005 Remaster]") == (1987, 2005)
    assert extract_years("No year here") == ()
    assert extract_years("Album 1800 2020") == (2020,)


def test_contains_phrase_requires_whole_tokens() -> None:
    assert contains_phrase("ac dc back in black", "back in black")
    assert not contains_phrase("ac dc back in black", "ack in black")
    assert not contains_phrase("halo", "halo beyonce")


def test_similarity_is_normalised_and_generous_with_containment() -> None:
    assert similarity("Beyoncé", "BEYONCE") == 1.0
    assert similarity("Halo", "Beyonce - Halo [FLAC]") >= 0.9
    assert similarity("Halo", "Completely Different") < 0.5
    assert similarity("", "Halo") == 0.0


def test_individual_track_is_accepted() -> None:
    scored = score_torrent(TRACK, SINGLE)

    assert scored.accepted
    assert scored.score >= 75
    assert scored.audio_format is AudioFormat.FLAC
    assert scored.release_kind is ReleaseKind.SINGLE
    assert scored.breakdown.title >= 0.9


def test_album_release_is_accepted_when_the_track_name_is_absent() -> None:
    scored = score_torrent(TRACK, ALBUM)

    assert scored.accepted, scored.rejected_reason
    assert scored.score >= 75
    assert scored.release_kind is ReleaseKind.ALBUM
    assert scored.breakdown.contains_track == 0.6


def test_album_match_ignores_edition_suffixes() -> None:
    track = Track(
        title="Halo",
        artists=("Beyoncé",),
        album="I Am... Sasha Fierce (Deluxe Edition)",
        release_year=2008,
    )

    scored = score_torrent(track, ALBUM)

    assert scored.accepted, scored.rejected_reason
    assert scored.release_kind is ReleaseKind.ALBUM


def test_wrong_artist_is_rejected() -> None:
    scored = score_torrent(
        Track(title="Halo", artists=("Adele",), album="25", release_year=2015), ALBUM
    )

    assert not scored.accepted
    assert "artist does not match" in (scored.rejected_reason or "")


def test_unrelated_release_by_the_same_artist_is_rejected() -> None:
    track = Track(title="Halo", artists=("Beyoncé",), album="Lemonade", release_year=2016)
    other = torrent("Beyonce - Renaissance (2022) [FLAC]")

    scored = score_torrent(track, other)

    assert not scored.accepted
    assert "not in the release name" in (scored.rejected_reason or "")


def test_lossy_release_is_rejected_when_flac_is_preferred() -> None:
    mp3 = torrent("Beyonce - Halo [MP3 320]")

    assert not score_torrent(TRACK, mp3).accepted
    assert "lossy" in (score_torrent(TRACK, mp3).rejected_reason or "")

    relaxed = MatchOptions(prefer_flac=False, min_match_score=0.0)
    assert score_torrent(TRACK, mp3, options=relaxed).accepted


def test_too_few_seeders_is_rejected() -> None:
    scored = score_torrent(TRACK, torrent("Beyonce - Halo [FLAC]", seeders=0))

    assert not scored.accepted
    assert "seeder" in (scored.rejected_reason or "")


def test_karaoke_and_tribute_versions_are_rejected() -> None:
    for name in (
        "Beyonce - Halo (Karaoke Version) [FLAC]",
        "Halo - Beyonce Tribute Band [FLAC]",
    ):
        scored = score_torrent(TRACK, torrent(name))
        assert not scored.accepted, name
        assert "unwanted variant" in (scored.rejected_reason or "")


def test_live_and_remix_releases_are_not_blanket_rejected() -> None:
    # Only unambiguous fake versions are gated; "live"/"remix" may be what the user wants.
    assert score_torrent(TRACK, torrent("Beyonce - Halo (Live) [FLAC]")).accepted


def test_album_downloads_can_be_disabled() -> None:
    options = MatchOptions(allow_album_downloads=False)

    assert not score_torrent(TRACK, ALBUM, options=options).accepted
    assert score_torrent(TRACK, SINGLE, options=options).accepted


def test_compilations_are_flagged() -> None:
    compilation = torrent("Beyonce - Discography Collection [FLAC]")

    assert score_torrent(TRACK, compilation).release_kind is ReleaseKind.COMPILATION


def test_below_threshold_is_not_accepted() -> None:
    decision = decide(TRACK, [SINGLE], options=MatchOptions(min_match_score=99.9))

    assert not decision.accepted
    assert decision.best is None
    assert "threshold" in decision.reason
    assert decision.confidence > 0


def test_no_results_is_explained() -> None:
    decision = decide(TRACK, [])

    assert not decision.accepted
    assert decision.reason == "no search results"
    assert decision.candidates == ()


def test_decide_picks_the_highest_scoring_candidate() -> None:
    weak = torrent("Beyonce - Halo (Live) [FLAC]", torrent_id="weak", seeders=3)
    decision = decide(TRACK, [weak, SINGLE, ALBUM])

    assert decision.accepted
    accepted = [candidate for candidate in decision.candidates if candidate.accepted]
    best = max(accepted, key=lambda candidate: candidate.score)
    assert decision.best is best
    scores = [candidate.score for candidate in decision.candidates]
    assert scores == sorted(scores, reverse=True)


def test_individual_tracks_are_preferred_over_albums() -> None:
    preferred = decide(TRACK, [ALBUM, SINGLE])
    relaxed = decide(TRACK, [ALBUM, SINGLE], options=MatchOptions(prefer_individual_tracks=False))

    assert preferred.best is not None and preferred.best.release_kind is ReleaseKind.SINGLE
    assert relaxed.best is not None and relaxed.best.release_kind is ReleaseKind.ALBUM


def test_decision_explains_the_best_rejection() -> None:
    decision = decide(TRACK, [torrent("Beyonce - Halo [MP3]")])

    assert not decision.accepted
    assert "lossy" in decision.reason


def test_duplicate_listings_are_collapsed() -> None:
    duplicate = TorrentResult(
        name="Beyonce - Halo [FLAC] (copy)", torrent_id=SINGLE.torrent_id, seeders=12
    )

    assert len(rank_candidates(TRACK, [SINGLE, duplicate])) == 1


def test_kind_tiebreak_follows_prefer_individual_tracks() -> None:
    zero_weights = {
        "title": 0.0,
        "artist": 0.0,
        "album": 0.0,
        "format": 0.0,
        "year": 0.0,
        "seeders": 0.0,
        "contains_track": 0.0,
    }
    single = torrent("Beyonce - Halo [FLAC] [Single]", torrent_id="single")
    album = torrent("Beyonce - I Am... Sasha Fierce (2008) [FLAC]", torrent_id="album")

    prefer_singles = MatchOptions(weights=zero_weights, prefer_individual_tracks=True)
    prefer_albums = MatchOptions(weights=zero_weights, prefer_individual_tracks=False)

    singles_first = rank_candidates(TRACK, [album, single], options=prefer_singles)
    albums_first = rank_candidates(TRACK, [album, single], options=prefer_albums)

    assert singles_first[0].result.torrent_id == "single"
    assert albums_first[0].result.torrent_id == "album"


def test_score_is_bounded_and_breakdown_is_consistent() -> None:
    for result in (SINGLE, ALBUM, torrent("Beyonce - Halo [MP3]")):
        scored = score_torrent(TRACK, result)
        assert 0 <= scored.score <= 100
        assert scored.breakdown.total == scored.score
        assert 0 <= scored.breakdown.title <= 1


def test_ambiguous_detects_close_candidates() -> None:
    zero = dict.fromkeys(DEFAULT_WEIGHTS, 0.0)
    options = MatchOptions(weights=zero, min_match_score=0.0)
    single = torrent("Beyonce - Halo [FLAC] [Single]", torrent_id="single")
    album = torrent("Beyonce - I Am... Sasha Fierce (2008) [FLAC]", torrent_id="album")

    decision = decide(TRACK, [single, album], options=options)

    assert decision.best is not None
    # The single gets a 3.0 preference bonus, so "close" depends on the margin.
    assert not decision.ambiguous(1.0)
    assert decision.ambiguous(5.0)


def test_not_ambiguous_with_a_single_candidate() -> None:
    decision = decide(TRACK, [SINGLE])

    assert not decision.ambiguous(50.0)


def test_not_ambiguous_when_rivals_are_rejected() -> None:
    zero = dict.fromkeys(DEFAULT_WEIGHTS, 0.0)
    options = MatchOptions(weights=zero, min_match_score=0.0)
    good = torrent("Beyonce - Halo [FLAC]", torrent_id="good")
    bad = torrent("Beyonce - Halo", torrent_id="bad", seeders=0)  # fails the seeder gate

    decision = decide(TRACK, [good, bad], options=options)

    assert decision.best is not None
    assert not decision.ambiguous(100.0)


def test_not_ambiguous_without_a_match() -> None:
    decision = decide(TRACK, [])

    assert not decision.ambiguous(100.0)

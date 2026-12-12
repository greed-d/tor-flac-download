"""Tests for the core domain models."""

from __future__ import annotations

import pytest

from flacdl.models import (
    TorrentResult,
    Track,
    TrackStatus,
    deduplicate_tracks,
    normalize_text,
)


def test_track_trims_and_normalises_fields() -> None:
    track = Track(
        title="  Song Title  ",
        artists=("  Artist One ", "", "Artist Two"),
        album="   ",
        duration_seconds=123.456789,
    )

    assert track.title == "Song Title"
    assert track.artists == ("Artist One", "Artist Two")
    assert track.album is None
    assert track.duration_seconds == 123.457


@pytest.mark.parametrize("title", ["", "   ", "\t\n"])
def test_track_requires_a_title(title: str) -> None:
    with pytest.raises(ValueError, match="title"):
        Track(title=title)


def test_track_rejects_invalid_metadata() -> None:
    with pytest.raises(ValueError, match="duration"):
        Track(title="Song", duration_seconds=-1)
    with pytest.raises(ValueError, match="release year"):
        Track(title="Song", release_year=1234)


def test_track_zeroes_invalid_numbers() -> None:
    track = Track(title="Song", track_number=0, disc_number=-3)

    assert track.track_number is None
    assert track.disc_number is None


def test_track_display_helpers() -> None:
    track = Track(title="Halo", artists=("Beyoncé",), album="I Am...", release_year=2008)

    assert track.artist == "Beyoncé"
    assert track.primary_artist == "Beyoncé"
    assert track.label == "Beyoncé - Halo"
    assert "I Am..." in track.describe()
    assert "2008" in track.describe()


def test_track_without_artists() -> None:
    track = Track(title="Untitled")

    assert track.artist == "Unknown Artist"
    assert track.primary_artist == ""


def test_dedup_key_prefers_spotify_id() -> None:
    a = Track(title="Song", artists=("Artist",), spotify_id="abc123")
    b = Track(title="Totally Different", artists=("Other",), spotify_id="abc123")

    assert a.dedup_key == b.dedup_key == "spotify:abc123"


def test_dedup_key_falls_back_to_metadata_and_ignores_formatting() -> None:
    a = Track(title="Halo", artists=("Beyonce",), album="I Am... Sasha Fierce")
    b = Track(title="  halo ", artists=("BEYONCÉ",), album="i am sasha fierce")

    assert a.dedup_key == b.dedup_key


def test_normalize_text() -> None:
    assert normalize_text("AC/DC - Back In Black!") == "ac dc back in black"
    assert normalize_text("Beyoncé") == "beyonce"
    assert normalize_text("   ") == ""
    assert normalize_text("Sigur Rós (Live)") == "sigur ros live"


def test_deduplicate_tracks_preserves_order_and_reindexes() -> None:
    first = Track(title="One", artists=("A",), spotify_id="1", playlist_index=5)
    duplicate = Track(title="One", artists=("A",), spotify_id="1", playlist_index=6)
    second = Track(title="Two", artists=("B",), spotify_id="2", playlist_index=7)

    unique, removed = deduplicate_tracks([first, duplicate, second])

    assert removed == 1
    assert [track.title for track in unique] == ["One", "Two"]
    assert [track.playlist_index for track in unique] == [0, 1]
    # The original objects are not mutated.
    assert first.playlist_index == 5


def test_track_status_terminal_flags() -> None:
    assert TrackStatus.COMPLETED.is_terminal
    assert TrackStatus.UNAVAILABLE.is_terminal
    assert not TrackStatus.PENDING.is_terminal
    assert not TrackStatus.DOWNLOADING.is_terminal


def test_describe_variants() -> None:
    with_album_and_year = Track(
        title="Halo", artists=("Beyoncé",), album="I Am...", release_year=2008
    )
    album_only = Track(title="Halo", artists=("Beyoncé",), album="I Am...")
    year_only = Track(title="Halo", artists=("Beyoncé",), release_year=2008)

    assert "I Am..." in with_album_and_year.describe()
    assert "2008" in with_album_and_year.describe()
    assert album_only.describe().endswith("(I Am...)")
    assert year_only.describe().endswith("(2008)")


def test_deduplicate_keeps_objects_when_indices_are_already_contiguous() -> None:
    first = Track(title="One", artists=("A",), spotify_id="1", playlist_index=0)
    second = Track(title="Two", artists=("B",), spotify_id="2", playlist_index=1)

    unique, removed = deduplicate_tracks([first, second])

    assert removed == 0
    assert unique[0] is first
    assert unique[1] is second


def test_torrent_result_validates_and_labels() -> None:
    with pytest.raises(ValueError, match="name"):
        TorrentResult(name="   ", torrent_id="1")
    with pytest.raises(ValueError, match="peer counts"):
        TorrentResult(name="Album", torrent_id="1", seeders=-1)

    result = TorrentResult(name="Album [FLAC]", torrent_id="42", seeders=7, size="320 MB")

    assert result.key == ("1337x", "42")
    assert "320 MB" in result.label
    assert "7 seeders" in result.label


def test_torrent_result_label_without_size() -> None:
    assert TorrentResult(name="Album", torrent_id="1", seeders=0).label == "Album (0 seeders)"

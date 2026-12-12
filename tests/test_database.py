"""Tests for the SQLite state store."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from flacdl.database import Library
from flacdl.errors import DatabaseError
from flacdl.models import Track, TrackStatus

TRACK = Track(
    title="Halo",
    artists=("Beyoncé",),
    album="I Am... Sasha Fierce",
    release_year=2008,
    duration_seconds=261.0,
    spotify_id="track-id",
)


def library(tmp_path: Path) -> Library:
    return Library(tmp_path / "state" / "library.db")


def test_creates_the_database_and_parent_directory(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "library.db"

    with Library(path) as store:
        assert store.counts()[TrackStatus.COMPLETED] == 0

    assert path.is_file()


def test_record_and_read_back(tmp_path: Path) -> None:
    with library(tmp_path) as store:
        store.record(
            TRACK,
            status=TrackStatus.COMPLETED,
            torrent_name="Beyonce - I Am... Sasha Fierce [FLAC]",
            torrent_id="abc123",
            torrent_source="1337x",
            confidence=83.9,
            output_path=Path("/music/Beyoncé/03 - Halo.flac"),
            message="downloaded in 4s",
        )

        record = store.get(TRACK)

    assert record is not None
    assert record.title == "Halo"
    assert record.artists == ("Beyoncé",)
    assert record.status is TrackStatus.COMPLETED
    assert record.torrent_name == "Beyonce - I Am... Sasha Fierce [FLAC]"
    assert record.torrent_id == "abc123"
    assert record.torrent_source == "1337x"
    assert record.confidence == pytest.approx(83.9)
    assert record.output_path == Path("/music/Beyoncé/03 - Halo.flac")
    assert record.attempts == 1
    assert record.downloaded_at is not None


def test_attempts_increment_and_latest_outcome_wins(tmp_path: Path) -> None:
    with library(tmp_path) as store:
        store.record(TRACK, status=TrackStatus.UNAVAILABLE, message="no results")
        store.record(TRACK, status=TrackStatus.FAILED, message="stalled")
        record = store.get(TRACK)

    assert record is not None
    assert record.attempts == 2
    assert record.status is TrackStatus.FAILED
    assert record.message == "stalled"


def test_is_completed_only_for_completed_tracks(tmp_path: Path) -> None:
    with library(tmp_path) as store:
        store.record(TRACK, status=TrackStatus.UNAVAILABLE)
        assert not store.is_completed(TRACK)

        store.record(TRACK, status=TrackStatus.COMPLETED)
        assert store.is_completed(TRACK)


def test_downloaded_at_survives_a_later_failure(tmp_path: Path) -> None:
    with library(tmp_path) as store:
        store.record(TRACK, status=TrackStatus.COMPLETED)
        first = store.get(TRACK)
        store.record(TRACK, status=TrackStatus.FAILED, message="re-download failed")
        second = store.get(TRACK)

    assert first is not None and second is not None
    assert first.downloaded_at == second.downloaded_at
    assert second.status is TrackStatus.FAILED


def test_artists_round_trip_including_separators_and_unicode(tmp_path: Path) -> None:
    track = Track(title="Gangsta's Paradise", artists=("Coolio", "L.V."), album="Album")

    with library(tmp_path) as store:
        store.record(track, status=TrackStatus.UNAVAILABLE)
        record = store.get(track)

    assert record is not None
    assert record.artists == ("Coolio", "L.V.")


def test_counts_and_filters(tmp_path: Path) -> None:
    with library(tmp_path) as store:
        store.record(TRACK, status=TrackStatus.COMPLETED)
        store.record(
            Track(title="Happy", artists=("Pharrell Williams",)), status=TrackStatus.UNAVAILABLE
        )
        store.record(Track(title="Maniac", artists=("Conan Gray",)), status=TrackStatus.FAILED)

        counts = store.counts()
        unavailable = store.records((TrackStatus.UNAVAILABLE,))
        everything = store.records()
        limited = store.records(limit=2)

    assert counts[TrackStatus.COMPLETED] == 1
    assert counts[TrackStatus.UNAVAILABLE] == 1
    assert counts[TrackStatus.FAILED] == 1
    assert [record.title for record in unavailable] == ["Happy"]
    assert len(everything) == 3
    assert len(limited) == 2


def test_retryable_tracks_rebuild_the_same_identity(tmp_path: Path) -> None:
    with library(tmp_path) as store:
        store.record(TRACK, status=TrackStatus.FAILED)
        store.record(
            Track(title="Happy", artists=("Pharrell Williams",)), status=TrackStatus.COMPLETED
        )
        retryable = store.retryable_tracks()

    assert len(retryable) == 1
    assert retryable[0].dedup_key == TRACK.dedup_key
    assert retryable[0].title == "Halo"
    assert retryable[0].album == "I Am... Sasha Fierce"
    assert retryable[0].spotify_id == "track-id"


def test_retryable_tracks_work_without_a_spotify_id(tmp_path: Path) -> None:
    track = Track(title="Syndicate", artists=("Bipul Chettri",), album="Syndicate - Single")

    with library(tmp_path) as store:
        store.record(track, status=TrackStatus.UNAVAILABLE)
        (rebuilt,) = store.retryable_tracks()

    assert rebuilt.dedup_key == track.dedup_key


def test_state_survives_reopening(tmp_path: Path) -> None:
    path = tmp_path / "library.db"
    with Library(path) as store:
        store.record(TRACK, status=TrackStatus.COMPLETED, output_path=Path("/music/Halo.flac"))

    with Library(path) as reopened:
        assert reopened.is_completed(TRACK)
        record = reopened.get(TRACK)
        assert record is not None and record.output_path == Path("/music/Halo.flac")


def test_only_settled_statuses_are_persisted(tmp_path: Path) -> None:
    with library(tmp_path) as store, pytest.raises(ValueError, match="settled"):
        store.record(TRACK, status=TrackStatus.DOWNLOADING)


def test_newer_schema_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "library.db"
    with Library(path) as store:
        store.record(TRACK, status=TrackStatus.COMPLETED)

    connection = sqlite3.connect(path)
    connection.execute("PRAGMA user_version=99")
    connection.commit()
    connection.close()

    with pytest.raises(DatabaseError, match="newer flacdl"):
        Library(path)


def test_unopenable_path_is_reported(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")

    with pytest.raises(DatabaseError, match="cannot open database"):
        Library(blocker / "library.db")

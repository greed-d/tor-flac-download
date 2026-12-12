"""Tests for track file selection and the download state machine."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from conftest import FakeBackend, FakeClock, make_status
from flacdl.config import DownloadConfig, SelectiveFallback
from flacdl.errors import DownloadError
from flacdl.models import Track
from flacdl.torrent.base import TorrentFile, TorrentState
from flacdl.torrent.manager import (
    DownloadProgress,
    TorrentDownloader,
    find_track_file,
    score_file,
)

TRACK = Track(
    title="Halo",
    artists=("Beyoncé",),
    album="I Am... Sasha Fierce",
    release_year=2008,
    track_number=3,
)

ALBUM_FILES = (
    TorrentFile(index=0, name="Album/01 - Intro.flac", size=1000),
    TorrentFile(index=1, name="Album/02 - Trouble.flac", size=1000),
    TorrentFile(index=2, name="Album/03 - Halo.flac", size=1000),
    TorrentFile(index=3, name="Album/cover.jpg", size=50),
)
HALO_FILE = "Album/03 - Halo.flac"


@dataclass
class FakeDiskUsage:
    free: int


# --------------------------------------------------------------------------------------
# File selection
# --------------------------------------------------------------------------------------
def test_finds_the_requested_track_inside_an_album() -> None:
    selection = find_track_file(ALBUM_FILES, TRACK)

    assert selection.file.name == HALO_FILE
    assert selection.file.index == 2
    assert selection.score >= 0.8


def test_ignores_non_audio_files() -> None:
    selection = find_track_file(ALBUM_FILES, TRACK)

    assert selection.file.is_audio


def test_prefers_flac_over_other_audio() -> None:
    files = (
        TorrentFile(index=0, name="Halo.mp3", size=100),
        TorrentFile(index=1, name="Halo.flac", size=900),
    )

    assert find_track_file(files, TRACK).file.name == "Halo.flac"


def test_track_number_breaks_ties_between_same_titles() -> None:
    files = (
        TorrentFile(index=0, name="01 - Halo.flac", size=100),
        TorrentFile(index=1, name="03 - Halo.flac", size=100),
    )

    assert find_track_file(files, TRACK).file.index == 1


def test_artist_in_filename_adds_confidence() -> None:
    track = Track(title="Halo", artists=("Beyoncé",))

    with_artist = score_file(TorrentFile(0, "Beyonce - Halo.flac", 1), track)
    without = score_file(TorrentFile(0, "Halo.flac", 1), track)

    assert with_artist.score > without.score


def test_unrelated_files_are_rejected() -> None:
    files = (
        TorrentFile(index=0, name="Album/01 - Trouble.flac", size=1000),
        TorrentFile(index=1, name="Album/02 - Crazy in Love.flac", size=1000),
    )

    with pytest.raises(DownloadError, match="look like"):
        find_track_file(files, TRACK)


def test_torrent_without_audio_is_rejected() -> None:
    files = (TorrentFile(index=0, name="Album/cover.jpg", size=50),)

    with pytest.raises(DownloadError, match="no audio files"):
        find_track_file(files, TRACK)


def test_torrent_without_flac_is_rejected_when_flac_is_preferred() -> None:
    files = (TorrentFile(index=0, name="03 - Halo.mp3", size=1000),)

    with pytest.raises(DownloadError, match="no FLAC file"):
        find_track_file(files, TRACK, prefer_flac=True)


def test_lossy_file_can_be_used_when_flac_is_not_required() -> None:
    files = (TorrentFile(index=0, name="03 - Halo.mp3", size=1000),)

    assert find_track_file(files, TRACK, prefer_flac=False).file.name == "03 - Halo.mp3"


# --------------------------------------------------------------------------------------
# Download state machine
# --------------------------------------------------------------------------------------
def downloader(
    backend: FakeBackend,
    save_path: Path,
    *,
    clock: FakeClock | None = None,
    disk_free: int = 10**12,
    **config_kwargs: object,
) -> TorrentDownloader:
    clock = clock or FakeClock()
    defaults: dict[str, object] = {
        "min_free_space_gb": 1.0,
        "stall_timeout_seconds": 5.0,
        "download_timeout_seconds": 60.0,
        "poll_interval_seconds": 1.0,
    }
    defaults.update(config_kwargs)
    return TorrentDownloader(
        backend,
        downloads=DownloadConfig(**defaults),
        save_path=save_path,
        clock=clock.clock,
        sleep=clock.sleep,
        disk_usage=lambda path: FakeDiskUsage(free=disk_free),
    )


def test_successful_selective_download(tmp_path: Path) -> None:
    target = tmp_path / "downloads" / HALO_FILE
    target.parent.mkdir(parents=True)
    target.write_bytes(b"flac")
    backend = FakeBackend(
        ALBUM_FILES,
        [
            make_status(
                state=TorrentState.DOWNLOADING,
                progress=0.4,
                download_rate=100,
                save_path=tmp_path / "downloads",
            ),
            make_status(
                state=TorrentState.COMPLETED, progress=1.0, save_path=tmp_path / "downloads"
            ),
        ],
    )

    outcome = downloader(backend, tmp_path / "downloads").download(TRACK, "magnet:?xt=urn:btih:x")

    # Added paused so files could be inspected before any payload was fetched.
    assert backend.added == [("magnet:?xt=urn:btih:x", str(tmp_path / "downloads"), True)]
    # Only the requested track was selected.
    assert backend.selected == [([2], True)]
    assert backend.resumed == ["hash123"]
    # Removed after completion but its files were kept.
    assert backend.removed == [("hash123", False)]
    assert outcome.path == target
    assert outcome.file.name == HALO_FILE
    assert outcome.seeding is False
    assert outcome.elapsed_seconds >= 0


def test_progress_callback_sees_each_poll(tmp_path: Path) -> None:
    target = tmp_path / "downloads" / HALO_FILE
    target.parent.mkdir(parents=True)
    target.write_bytes(b"flac")
    backend = FakeBackend(
        ALBUM_FILES,
        [
            make_status(progress=0.25, download_rate=10, save_path=tmp_path / "downloads"),
            make_status(progress=0.75, download_rate=10, save_path=tmp_path / "downloads"),
            make_status(
                state=TorrentState.COMPLETED, progress=1.0, save_path=tmp_path / "downloads"
            ),
        ],
    )
    seen: list[DownloadProgress] = []

    downloader(backend, tmp_path / "downloads").download(
        TRACK, "magnet:?xt=urn:btih:x", progress=seen.append
    )

    assert [item.percent for item in seen] == [25.0, 75.0, 100.0]
    assert all(item.track.title == "Halo" for item in seen)


def test_seeding_is_kept_when_requested(tmp_path: Path) -> None:
    backend = FakeBackend(
        ALBUM_FILES, [make_status(state=TorrentState.COMPLETED, progress=1.0, save_path=tmp_path)]
    )
    target = tmp_path / HALO_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"flac")

    outcome = downloader(backend, tmp_path, keep_seeding=True).download(
        TRACK, "magnet:?xt=urn:btih:x"
    )

    assert outcome.seeding is True
    assert backend.removed == []


def test_torrent_is_paused_when_removal_after_completion_is_disabled(tmp_path: Path) -> None:
    backend = FakeBackend(
        ALBUM_FILES, [make_status(state=TorrentState.COMPLETED, progress=1.0, save_path=tmp_path)]
    )
    target = tmp_path / HALO_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"flac")

    downloader(backend, tmp_path, remove_torrent_after_completion=False).download(
        TRACK, "magnet:?xt=urn:btih:x"
    )

    assert backend.paused == ["hash123"]
    assert backend.removed == []


def test_selective_download_can_be_disabled(tmp_path: Path) -> None:
    target = tmp_path / "downloads" / HALO_FILE
    target.parent.mkdir(parents=True)
    target.write_bytes(b"flac")
    backend = FakeBackend(
        ALBUM_FILES,
        [make_status(state=TorrentState.COMPLETED, progress=1.0, save_path=tmp_path / "downloads")],
    )

    downloader(backend, tmp_path / "downloads", selective_download=False).download(
        TRACK, "magnet:?xt=urn:btih:x"
    )

    assert backend.selected == [([0, 1, 2, 3], True)]


def test_missing_track_aborts_and_pauses(tmp_path: Path) -> None:
    backend = FakeBackend(
        (TorrentFile(index=0, name="Album/01 - Trouble.flac", size=100),),
        [make_status(progress=0.1)],
    )

    with pytest.raises(DownloadError, match="look like"):
        downloader(backend, tmp_path).download(TRACK, "magnet:?xt=urn:btih:x")

    assert backend.resumed == []
    assert backend.paused == ["hash123"]  # left stopped, not deleted


def test_torrent_without_flac_aborts(tmp_path: Path) -> None:
    backend = FakeBackend((TorrentFile(index=0, name="03 - Halo.mp3", size=100),), [make_status()])

    with pytest.raises(DownloadError, match="no FLAC file"):
        downloader(backend, tmp_path).download(TRACK, "magnet:?xt=urn:btih:x")


def test_stalled_download_fails(tmp_path: Path) -> None:
    backend = FakeBackend(
        ALBUM_FILES,
        [
            make_status(
                state=TorrentState.STALLED, progress=0.4, download_rate=0, save_path=tmp_path
            )
        ],
    )

    with pytest.raises(DownloadError, match="stalled"):
        downloader(backend, tmp_path, stall_timeout_seconds=3.0).download(
            TRACK, "magnet:?xt=urn:btih:x"
        )

    assert backend.paused == ["hash123"]


def test_download_timeout_fails(tmp_path: Path) -> None:
    # Progress keeps increasing, so only the overall deadline can stop it.
    statuses = [
        make_status(progress=index / 100, download_rate=10, save_path=tmp_path)
        for index in range(1, 30)
    ]
    backend = FakeBackend(ALBUM_FILES, statuses)

    with pytest.raises(DownloadError, match="exceeded"):
        downloader(backend, tmp_path, download_timeout_seconds=5.0).download(
            TRACK, "magnet:?xt=urn:btih:x"
        )


def test_metadata_timeout_fails(tmp_path: Path) -> None:
    backend = FakeBackend((), [make_status()])

    with pytest.raises(DownloadError, match="metadata"):
        downloader(backend, tmp_path, stall_timeout_seconds=3.0).download(
            TRACK, "magnet:?xt=urn:btih:x"
        )

    # It tried running the torrent to fetch metadata, then stopped it again.
    assert backend.resumed == ["hash123"]
    assert "hash123" in backend.paused


def test_metadata_is_fetched_by_running_the_torrent_briefly(tmp_path: Path) -> None:
    """Clients without stop_condition only reveal the file list while running."""
    target = tmp_path / "downloads" / HALO_FILE
    target.parent.mkdir(parents=True)
    target.write_bytes(b"flac")

    class SlowMetadataBackend(FakeBackend):
        def __init__(self) -> None:
            status = make_status(
                state=TorrentState.COMPLETED,
                progress=1.0,
                save_path=tmp_path / "downloads",
            )
            super().__init__((), [status])
            self.running = False

        def resume(self, torrent_hash: str) -> None:
            super().resume(torrent_hash)
            self.running = True

        def pause(self, torrent_hash: str) -> None:
            super().pause(torrent_hash)
            self.running = False

        def files(self, torrent_hash: str) -> tuple[TorrentFile, ...]:
            return tuple(ALBUM_FILES) if self.running else ()

    backend = SlowMetadataBackend()

    outcome = downloader(backend, tmp_path / "downloads").download(TRACK, "magnet:?xt=urn:btih:x")

    assert outcome.file.name == HALO_FILE
    assert backend.resumed == ["hash123", "hash123"]  # metadata run + real download
    assert backend.selected == [([2], True)]


def test_torrent_error_state_fails_fast(tmp_path: Path) -> None:
    backend = FakeBackend(
        ALBUM_FILES, [make_status(state=TorrentState.ERROR, progress=0.1, save_path=tmp_path)]
    )

    with pytest.raises(DownloadError, match="failed in state"):
        downloader(backend, tmp_path).download(TRACK, "magnet:?xt=urn:btih:x")


def test_missing_file_after_completion_fails(tmp_path: Path) -> None:
    backend = FakeBackend(
        ALBUM_FILES, [make_status(state=TorrentState.COMPLETED, progress=1.0, save_path=tmp_path)]
    )

    with pytest.raises(DownloadError, match="file is missing"):
        downloader(backend, tmp_path).download(TRACK, "magnet:?xt=urn:btih:x")


def test_insufficient_disk_space_fails_before_adding(tmp_path: Path) -> None:
    backend = FakeBackend(ALBUM_FILES, [make_status()])

    with pytest.raises(DownloadError, match="not enough free space"):
        downloader(backend, tmp_path, disk_free=1_000_000, min_free_space_gb=5.0).download(
            TRACK, "magnet:?xt=urn:btih:x"
        )

    assert backend.added == []


# --------------------------------------------------------------------------------------
# Selective-download fallback
# --------------------------------------------------------------------------------------
class NoSelectiveBackend(FakeBackend):
    """Simulates a backend that can only download whole torrents."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.calls: list[list[int]] = []

    def select_files(
        self, torrent_hash: str, indices: Sequence[int], *, download: bool = True
    ) -> None:
        self.calls.append(list(indices))
        if download and len(indices) == 1:
            raise NotImplementedError("no per-file selection")
        super().select_files(torrent_hash, indices, download=download)


def selective_downloader(
    backend: FakeBackend, save_path: Path, **config_kwargs: object
) -> TorrentDownloader:
    clock = FakeClock()
    defaults: dict[str, object] = {
        "min_free_space_gb": 0.0,
        "stall_timeout_seconds": 5.0,
        "download_timeout_seconds": 60.0,
        "poll_interval_seconds": 1.0,
    }
    defaults.update(config_kwargs)
    return TorrentDownloader(
        backend,
        downloads=DownloadConfig(**defaults),
        save_path=save_path,
        clock=clock.clock,
        sleep=clock.sleep,
        disk_usage=lambda path: FakeDiskUsage(free=10**12),
    )


def test_backend_without_selection_falls_back_to_the_whole_torrent(tmp_path: Path) -> None:
    target = tmp_path / "downloads" / HALO_FILE
    target.parent.mkdir(parents=True)
    target.write_bytes(b"flac")
    backend = NoSelectiveBackend(
        ALBUM_FILES,
        [make_status(state=TorrentState.COMPLETED, progress=1.0, save_path=tmp_path / "downloads")],
    )

    outcome = selective_downloader(backend, tmp_path / "downloads").download(
        TRACK, "magnet:?xt=urn:btih:x"
    )

    assert outcome.file.name == HALO_FILE
    # Tried the single file, then re-selected everything.
    assert backend.calls == [[2], [0, 1, 2, 3]]


def test_backend_without_selection_can_fail_instead(tmp_path: Path) -> None:
    backend = NoSelectiveBackend(ALBUM_FILES, [make_status(state=TorrentState.STALLED)])

    with pytest.raises(DownloadError, match="selective"):
        selective_downloader(backend, tmp_path, selective_fallback=SelectiveFallback.FAIL).download(
            TRACK, "magnet:?xt=urn:btih:x"
        )

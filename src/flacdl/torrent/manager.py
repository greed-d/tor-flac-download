"""Backend-independent download orchestration.

Two responsibilities:

* **File selection** — decide which file inside a torrent is the requested track,
  using the file names reported by the backend (title/artist/track number/format).
  This is why we add torrents paused: selection happens before any payload is
  fetched, so a full album never has to be downloaded to extract one track.
* **Download state machine** — apply the selection, resume, poll until the selected
  file is complete, and clean up according to ``[downloads]`` settings. Stalls and
  hard timeouts are failures, not hangs.

The module never imports a concrete backend, so it is fully testable with a fake.
"""

from __future__ import annotations

import logging
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from flacdl.config import DownloadConfig, SelectiveFallback
from flacdl.errors import DownloadError
from flacdl.models import Track, normalize_text
from flacdl.search.matcher import contains_phrase, similarity
from flacdl.torrent.base import (
    DownloadBackend,
    DownloadStatus,
    TorrentFile,
)

__all__ = [
    "DownloadOutcome",
    "DownloadProgress",
    "FileScore",
    "FileSelection",
    "FileSelector",
    "TorrentDownloader",
    "find_track_file",
    "score_file",
]

logger = logging.getLogger("flacdl.torrent.manager")

#: A filename must be at least this similar to the title to be considered at all.
MIN_TITLE_MATCH = 0.6
#: Below this combined score a candidate is not considered the requested track.
MIN_FILE_SCORE = 0.6

ProgressCallback = Callable[["DownloadProgress"], None]


class DiskUsage(Protocol):
    """The part of ``shutil.disk_usage``'s result this module needs."""

    @property
    def free(self) -> int: ...


@dataclass(frozen=True, slots=True)
class FileScore:
    """How well one file inside a torrent matches the requested track."""

    file: TorrentFile
    score: float
    title_match: float


@dataclass(frozen=True, slots=True)
class FileSelection:
    """The chosen file plus close alternatives (for logs and interactive choice)."""

    file: TorrentFile
    score: float
    alternatives: tuple[TorrentFile, ...] = ()


@dataclass(frozen=True, slots=True)
class DownloadProgress:
    """Progress snapshot handed to the caller's callback."""

    track: Track
    file: TorrentFile
    status: DownloadStatus

    @property
    def percent(self) -> float:
        return round(self.status.progress * 100, 1)


@dataclass(frozen=True, slots=True)
class DownloadOutcome:
    """Result of a successful single-track download."""

    track: Track
    torrent_hash: str
    file: TorrentFile
    path: Path
    elapsed_seconds: float
    seeding: bool


FileSelector = Callable[..., FileSelection]


def _has_track_number(name: str, number: int) -> bool:
    """Whether a filename begins a token with the track number (``03`` matches 3)."""
    for token in name.split():
        digits = token.lstrip("0")
        if digits.isdigit() and int(digits) == number:
            return True
    return False


def score_file(file: TorrentFile, track: Track) -> FileScore:
    """Score one file inside a torrent against the requested track."""
    name = normalize_text(file.name)
    title_match = 1.0 if contains_phrase(name, track.title) else similarity(track.title, file.name)

    score = 0.5 if file.is_flac else (0.35 if file.is_lossless else 0.1)
    score += 0.4 * title_match
    if track.primary_artist and contains_phrase(name, track.primary_artist):
        score += 0.05
    if track.track_number is not None and _has_track_number(name, track.track_number):
        score += 0.1

    return FileScore(file=file, score=min(1.0, round(score, 4)), title_match=title_match)


def find_track_file(
    files: Sequence[TorrentFile], track: Track, *, prefer_flac: bool = True
) -> FileSelection:
    """Pick the requested track's file, or explain why none of them fits."""
    audio = [file for file in files if file.is_audio]
    if not audio:
        raise DownloadError(f"torrent contains no audio files ({len(files)} file(s) total)")

    if prefer_flac:
        candidates = [file for file in audio if file.is_flac]
        if not candidates:
            raise DownloadError(
                f"torrent contains no FLAC file ({len(audio)} other audio file(s) found)"
            )
    else:
        candidates = audio

    scored = sorted(
        (score_file(file, track) for file in candidates),
        key=lambda item: (-item.score, -item.title_match, item.file.index),
    )
    qualified = [item for item in scored if item.title_match >= MIN_TITLE_MATCH]
    if not qualified:
        raise DownloadError(
            f"none of the {len(candidates)} audio file(s) in the torrent look like {track.label!r}"
        )

    best = qualified[0]
    if best.score < MIN_FILE_SCORE:
        raise DownloadError(
            f"best matching file {best.file.name!r} scored {best.score:.2f}, "
            f"below the {MIN_FILE_SCORE:.2f} threshold"
        )
    return FileSelection(
        file=best.file,
        score=best.score,
        alternatives=tuple(item.file for item in qualified[1:5]),
    )


class TorrentDownloader:
    """Download exactly one track from a magnet link."""

    def __init__(
        self,
        backend: DownloadBackend,
        *,
        downloads: DownloadConfig,
        save_path: Path,
        prefer_flac: bool = True,
        selector: FileSelector = find_track_file,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        disk_usage: Callable[[Path], DiskUsage] = shutil.disk_usage,
    ) -> None:
        self._backend = backend
        self._downloads = downloads
        self._save_path = save_path
        self._prefer_flac = prefer_flac
        self._selector = selector
        self._clock = clock
        self._sleep = sleep
        self._disk_usage = disk_usage

    def download(
        self,
        track: Track,
        magnet: str,
        *,
        progress: ProgressCallback | None = None,
    ) -> DownloadOutcome:
        """Download the requested track, returning where it landed.

        The torrent is added paused, its file list is inspected, only the matching
        FLAC is selected, and the download is then resumed and polled to completion.
        """
        started = self._clock()
        self._ensure_space()
        torrent_hash = self._backend.add_magnet(magnet, save_path=self._save_path, paused=True)
        logger.info("queued torrent %s for %s", torrent_hash, track.label)

        try:
            files = self._await_metadata(torrent_hash)
            selection = self._selector(files, track, prefer_flac=self._prefer_flac)
            logger.info(
                "selected %r from torrent %s (file score %.2f)",
                selection.file.name,
                torrent_hash,
                selection.score,
            )
            self._apply_selection(torrent_hash, files, selection)
            self._backend.resume(torrent_hash)
            status = self._wait_for_completion(
                torrent_hash, track, selection.file, started, progress
            )
        except Exception:
            self._abort(torrent_hash)
            raise

        path = (status.save_path or self._save_path) / selection.file.name
        if not path.is_file():
            raise DownloadError(f"download reported complete but the file is missing: {path}")

        seeding = self._finish(torrent_hash)
        return DownloadOutcome(
            track=track,
            torrent_hash=torrent_hash,
            file=selection.file,
            path=path,
            elapsed_seconds=round(self._clock() - started, 1),
            seeding=seeding,
        )

    # -- steps ------------------------------------------------------------------------
    def _ensure_space(self) -> None:
        try:
            self._save_path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DownloadError(
                f"cannot create download directory {self._save_path}: {exc}"
            ) from exc

        required = int(self._downloads.min_free_space_gb * 1_000_000_000)
        try:
            free = self._disk_usage(self._save_path).free
        except OSError as exc:
            raise DownloadError(f"cannot check free space in {self._save_path}: {exc}") from exc
        if free < required:
            raise DownloadError(
                f"not enough free space in {self._save_path}: "
                f"{free / 1e9:.1f} GB available, {required / 1e9:.1f} GB required"
            )

    def _await_metadata(self, torrent_hash: str) -> tuple[TorrentFile, ...]:
        """Wait for the file list, nudging the torrent if it needs to run for it.

        With a magnet link qBittorrent only learns the file list from peers, which
        requires the torrent to be running. The backend normally adds it with
        ``stop_condition=MetadataReceived``, so this returns quickly; on clients
        without that feature the torrent has to be started briefly and stopped again
        before file selection.
        """
        timeout = self._downloads.stall_timeout_seconds
        files = self._await_files(torrent_hash, min(timeout, 10.0))
        if files:
            return files

        logger.info("metadata unavailable while stopped; running briefly to fetch it")
        self._backend.resume(torrent_hash)
        try:
            files = self._await_files(torrent_hash, timeout)
        finally:
            self._backend.pause(torrent_hash)
        if not files:
            raise DownloadError(
                f"timed out after {timeout:.0f}s waiting for torrent metadata "
                f"(torrent {torrent_hash})"
            )
        return files

    def _await_files(self, torrent_hash: str, timeout: float) -> tuple[TorrentFile, ...]:
        deadline = self._clock() + timeout
        while self._clock() < deadline:
            files = tuple(self._backend.files(torrent_hash))
            if files:
                return files
            self._sleep(self._downloads.poll_interval_seconds)
        return ()

    def _apply_selection(
        self, torrent_hash: str, files: Sequence[TorrentFile], selection: FileSelection
    ) -> None:
        if not self._downloads.selective_download:
            self._backend.select_files(torrent_hash, [file.index for file in files], download=True)
            return
        try:
            self._backend.select_files(torrent_hash, [selection.file.index], download=True)
        except NotImplementedError as exc:
            if self._downloads.selective_fallback is SelectiveFallback.FAIL:
                raise DownloadError(
                    "backend does not support selective downloads and "
                    "downloads.selective_fallback is 'fail'"
                ) from exc
            logger.warning("backend cannot select files; downloading the whole torrent instead")
            self._backend.select_files(torrent_hash, [file.index for file in files], download=True)

    def _wait_for_completion(
        self,
        torrent_hash: str,
        track: Track,
        file: TorrentFile,
        started: float,
        progress: ProgressCallback | None,
    ) -> DownloadStatus:
        last_progress = -1.0
        last_activity = self._clock()
        while True:
            status = self._backend.status(torrent_hash)
            if status.state.is_failed:
                raise DownloadError(
                    f"torrent {torrent_hash} failed in state {status.state} "
                    f"({status.name or 'unknown name'})"
                )
            if progress is not None:
                progress(DownloadProgress(track=track, file=file, status=status))
            if status.complete:
                return status

            now = self._clock()
            if status.progress > last_progress + 1e-9 or status.download_rate > 0:
                last_progress = status.progress
                last_activity = now

            stalled_for = now - last_activity
            if stalled_for > self._downloads.stall_timeout_seconds:
                raise DownloadError(
                    f"download stalled for {stalled_for:.0f}s at "
                    f"{status.progress * 100:.1f}% (torrent {torrent_hash})"
                )
            if now - started > self._downloads.download_timeout_seconds:
                raise DownloadError(
                    f"download exceeded {self._downloads.download_timeout_seconds:.0f}s "
                    f"at {status.progress * 100:.1f}% (torrent {torrent_hash})"
                )
            self._sleep(self._downloads.poll_interval_seconds)

    def _finish(self, torrent_hash: str) -> bool:
        """Apply seeding/cleanup policy after a completed download."""
        if self._downloads.keep_seeding:
            logger.info("keeping torrent %s seeding", torrent_hash)
            return True
        if self._downloads.remove_torrent_after_completion:
            self._backend.remove(torrent_hash, delete_files=False)
        else:
            self._backend.pause(torrent_hash)
        return False

    def _abort(self, torrent_hash: str) -> None:
        """Leave the torrent queued but stopped so data can be resumed or inspected."""
        try:
            self._backend.pause(torrent_hash)
        except DownloadError as exc:  # cleanup must not mask the original failure
            logger.warning("could not pause torrent %s: %s", torrent_hash, exc)

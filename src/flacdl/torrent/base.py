"""BitTorrent backend interface.

A backend owns *transport*: adding torrents, choosing which files inside a torrent
to fetch, reporting progress and cleaning up. Everything that decides **what** to
download (track-level ranking in :mod:`flacdl.search`, file-level matching and the
download state machine in :mod:`flacdl.torrent.manager`) is backend-independent, so
qBittorrent can be swapped for libtorrent later without touching either.

All peer counts are bytes, all progress values are 0.0-1.0, all times are seconds.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import ClassVar, Protocol, runtime_checkable

__all__ = [
    "AUDIO_SUFFIXES",
    "DownloadBackend",
    "DownloadStatus",
    "FilePriority",
    "TorrentFile",
    "TorrentState",
]

#: File extensions we consider audio when inspecting torrent contents.
AUDIO_SUFFIXES: frozenset[str] = frozenset(
    {".flac", ".wav", ".ape", ".alac", ".aiff", ".aif", ".mp3", ".m4a", ".ogg", ".opus", ".wv"}
)
LOSSLESS_SUFFIXES: frozenset[str] = frozenset(
    {".flac", ".wav", ".ape", ".alac", ".aiff", ".aif", ".wv"}
)


class FilePriority(StrEnum):
    """qBittorrent-style file selection."""

    SKIP = "skip"
    NORMAL = "normal"


class TorrentState(StrEnum):
    """Normalised download state across backends."""

    QUEUED = "queued"
    DOWNLOADING = "downloading"
    STALLED = "stalled"
    CHECKING = "checking"
    COMPLETED = "completed"
    PAUSED = "paused"
    ERROR = "error"
    MISSING_FILES = "missing_files"
    UNKNOWN = "unknown"

    @property
    def is_failed(self) -> bool:
        return self in (TorrentState.ERROR, TorrentState.MISSING_FILES)


@dataclass(frozen=True, slots=True)
class TorrentFile:
    """One file inside a torrent, as reported by the backend."""

    index: int
    name: str
    size: int
    progress: float = 0.0
    priority: FilePriority = FilePriority.NORMAL

    @property
    def suffix(self) -> str:
        return Path(self.name).suffix.lower()

    @property
    def is_audio(self) -> bool:
        return self.suffix in AUDIO_SUFFIXES

    @property
    def is_lossless(self) -> bool:
        return self.suffix in LOSSLESS_SUFFIXES

    @property
    def is_flac(self) -> bool:
        return self.suffix == ".flac"

    @property
    def is_selected(self) -> bool:
        return self.priority is FilePriority.NORMAL


@dataclass(frozen=True, slots=True)
class DownloadStatus:
    """Snapshot of a torrent's progress."""

    torrent_hash: str
    name: str
    state: TorrentState
    progress: float
    download_rate: int = 0
    eta_seconds: int | None = None
    downloaded: int = 0
    total: int = 0
    save_path: Path = Path()
    files: tuple[TorrentFile, ...] = ()

    @property
    def complete(self) -> bool:
        return self.state is TorrentState.COMPLETED or self.progress >= 0.999


@runtime_checkable
class DownloadBackend(Protocol):
    """Structural interface implemented by every BitTorrent backend."""

    name: ClassVar[str]

    def health_check(self) -> str:
        """Return a human-readable version string, or raise ``DownloadError``."""
        ...

    def add_magnet(self, magnet: str, *, save_path: Path, paused: bool = True) -> str:
        """Queue a magnet link and return its torrent hash."""
        ...

    def add_torrent_file(self, path: Path, *, save_path: Path, paused: bool = True) -> str:
        """Queue a ``.torrent`` file and return its torrent hash."""
        ...

    def files(self, torrent_hash: str) -> Sequence[TorrentFile]:
        """List the files inside a torrent (empty until metadata is available)."""
        ...

    def select_files(
        self, torrent_hash: str, indices: Sequence[int], *, download: bool = True
    ) -> None:
        """Download only ``indices`` (or all files when ``download`` is false)."""
        ...

    def status(self, torrent_hash: str) -> DownloadStatus:
        """Return the current progress of a torrent."""
        ...

    def pause(self, torrent_hash: str) -> None: ...

    def resume(self, torrent_hash: str) -> None: ...

    def remove(self, torrent_hash: str, *, delete_files: bool = False) -> None: ...

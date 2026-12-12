"""BitTorrent downloading: backend interface, qBittorrent implementation, manager."""

from __future__ import annotations

from flacdl.torrent.base import (
    AUDIO_SUFFIXES,
    DownloadBackend,
    DownloadStatus,
    FilePriority,
    TorrentFile,
    TorrentState,
)
from flacdl.torrent.manager import (
    DownloadOutcome,
    DownloadProgress,
    FileSelection,
    TorrentDownloader,
    find_track_file,
    score_file,
)
from flacdl.torrent.qbittorrent import QBittorrentBackend, hash_from_magnet

__all__ = [
    "AUDIO_SUFFIXES",
    "DownloadBackend",
    "DownloadOutcome",
    "DownloadProgress",
    "DownloadStatus",
    "FilePriority",
    "FileSelection",
    "QBittorrentBackend",
    "TorrentDownloader",
    "TorrentFile",
    "TorrentState",
    "find_track_file",
    "hash_from_magnet",
    "score_file",
]

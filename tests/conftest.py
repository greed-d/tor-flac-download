"""Shared pytest fixtures and helpers."""

from __future__ import annotations

import csv
import io
import struct
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar, Protocol

import mutagen.flac
import pytest

from flacdl.errors import SearchError
from flacdl.models import TorrentResult
from flacdl.torrent.base import DownloadStatus, TorrentFile, TorrentState

#: A realistic (abridged) set of Exportify columns.
EXPORTIFY_HEADER = (
    "Track URI",
    "Track Name",
    "Album Name",
    "Artist Name(s)",
    "Release Date",
    "Duration (ms)",
    "Popularity",
    "Explicit",
    "Added At",
    "Record Label",
    "Spotify Track ID",
)

EXPORTIFY_ROWS: tuple[tuple[str, ...], ...] = (
    (
        "spotify:track:4uLU6hMCjMI75M1A2tKUQC",
        "Never Gonna Give You Up",
        "Whenever You Need Somebody",
        "Rick Astley",
        "1987-11-12",
        "213572",
        "80",
        "false",
        "2024-01-02T03:04:05Z",
        "RCA",
        "4uLU6hMCjMI75M1A2tKUQC",
    ),
    (
        "spotify:track:60nZcImufyMA1MKQY3dcCH",
        "Happy",
        "G I R L",
        "Pharrell Williams",
        "2014-03-03",
        "232880",
        "84",
        "false",
        "2024-01-02T03:04:06Z",
        "Columbia",
        "60nZcImufyMA1MKQY3dcCH",
    ),
    (
        "spotify:track:0VjIjW4GlUZAMYd2vXMi3b",
        "Blinding Lights",
        "After Hours",
        "The Weeknd",
        "2020-03-20",
        "200040",
        "89",
        "false",
        "2024-01-02T03:04:07Z",
        "XO",
        "0VjIjW4GlUZAMYd2vXMi3b",
    ),
)


def render_csv(
    rows: Iterable[Mapping[str, str]] | Iterable[Iterable[str]],
    *,
    header: Iterable[str] = EXPORTIFY_HEADER,
) -> str:
    """Build CSV text from row mappings (keyed by header) or row sequences."""
    buffer = io.StringIO(newline="")
    header = list(header)
    writer = csv.writer(buffer)
    writer.writerow(header)
    for row in rows:
        if isinstance(row, Mapping):
            writer.writerow([row.get(column, "") for column in header])
        else:
            writer.writerow(list(row))
    return buffer.getvalue()


@pytest.fixture
def exportify_csv(tmp_path: Path) -> Path:
    """A well-formed three-track Exportify CSV on disk."""
    path = tmp_path / "playlist.csv"
    path.write_text(render_csv(EXPORTIFY_ROWS), encoding="utf-8")
    return path


def make_flac_bytes(
    *,
    seconds: float = 3.0,
    sample_rate: int = 44100,
    bits: int = 16,
    channels: int = 2,
) -> bytes:
    """Minimal but valid FLAC: the ``fLaC`` marker plus a STREAMINFO block.

    mutagen reads the stream parameters from STREAMINFO, so this is enough for real
    format/duration/sample-rate assertions without shipping binary fixtures.
    """
    total_samples = int(seconds * sample_rate)
    packed = (sample_rate << 44) | ((channels - 1) << 41) | ((bits - 1) << 36) | total_samples
    streaminfo = (
        struct.pack(">HH", 4096, 4096)
        + b"\x00\x00\x10\x00\x00\x10"
        + packed.to_bytes(8, "big")
        + b"\x00" * 16
    )
    return b"fLaC" + bytes([0x80]) + len(streaminfo).to_bytes(3, "big") + streaminfo


def write_flac(path: Path, **kwargs: object) -> Path:
    """Write a minimal valid FLAC file, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(make_flac_bytes(**kwargs))  # type: ignore[arg-type]
    return path


#: mutagen's FLAC constructor has no type annotations; call it through ``Any``.
_FlacFile: Any = mutagen.flac.FLAC


def tag_flac(path: Path, **tags: str) -> Path:
    """Attach Vorbis comments to a FLAC file."""
    audio = _FlacFile(str(path))
    for key, value in tags.items():
        audio[key] = value
    audio.save()
    return path


class CsvWriter(Protocol):
    """Type of the ``write_csv`` fixture."""

    def __call__(self, text: str, name: str = ..., encoding: str = ...) -> Path: ...


class FakeSearchProvider:
    """In-memory search provider for engine and CLI tests."""

    name: ClassVar[str] = "fake"

    def __init__(
        self,
        responses: Mapping[str, Sequence[TorrentResult]] | None = None,
        *,
        fail_with: Exception | None = None,
    ) -> None:
        self.responses = dict(responses or {})
        self.fail_with: Exception | None = fail_with
        self.calls: list[tuple[str, int]] = []
        #: torrent ids whose magnet was resolved, in order.
        self.resolved: list[str] = []

    def search(self, query: str, *, limit: int) -> Sequence[TorrentResult]:
        self.calls.append((query, limit))
        if self.fail_with is not None:
            if isinstance(self.fail_with, SearchError):
                raise self.fail_with
            raise SearchError(str(self.fail_with))
        return self.responses.get(query, [])

    def resolve_magnet(self, result: TorrentResult) -> str:
        self.resolved.append(result.torrent_id)
        return "magnet:?xt=urn:btih:fake"


class FakeClock:
    """Deterministic clock whose sleeps advance time."""

    def __init__(self) -> None:
        self.now = 1_000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeBackend:
    """In-memory BitTorrent backend for downloader and CLI tests."""

    name: ClassVar[str] = "fake"

    def __init__(
        self,
        files: Iterable[TorrentFile] = (),
        statuses: Iterable[DownloadStatus] = (),
        *,
        version: str = "9.9.9",
        torrent_hash: str = "hash123",
    ) -> None:
        self._files = list(files)
        self._statuses = list(statuses)
        self._version = version
        self._hash = torrent_hash
        self.added: list[tuple[str, str, bool]] = []
        self.selected: list[tuple[list[int], bool]] = []
        self.paused: list[str] = []
        self.resumed: list[str] = []
        self.removed: list[tuple[str, bool]] = []
        self.status_calls = 0

    @property
    def hash(self) -> str:
        return self._hash

    def health_check(self) -> str:
        return self._version

    def add_magnet(self, magnet: str, *, save_path: Path, paused: bool = True) -> str:
        self.added.append((magnet, str(save_path), paused))
        return self._hash

    def add_torrent_file(self, path: Path, *, save_path: Path, paused: bool = True) -> str:
        self.added.append((str(path), str(save_path), paused))
        return self._hash

    def files(self, torrent_hash: str) -> Sequence[TorrentFile]:
        return tuple(self._files)

    def select_files(
        self, torrent_hash: str, indices: Sequence[int], *, download: bool = True
    ) -> None:
        self.selected.append((list(indices), download))

    def status(self, torrent_hash: str) -> DownloadStatus:
        self.status_calls += 1
        if not self._statuses:  # pragma: no cover - guards test mistakes
            raise AssertionError("FakeBackend ran out of scripted statuses")
        if len(self._statuses) > 1:
            return self._statuses.pop(0)
        return self._statuses[0]

    def pause(self, torrent_hash: str) -> None:
        self.paused.append(torrent_hash)

    def resume(self, torrent_hash: str) -> None:
        self.resumed.append(torrent_hash)

    def remove(self, torrent_hash: str, *, delete_files: bool = False) -> None:
        self.removed.append((torrent_hash, delete_files))


def make_status(
    *,
    state: TorrentState = TorrentState.DOWNLOADING,
    progress: float = 0.0,
    download_rate: int = 0,
    save_path: Path | None = None,
) -> DownloadStatus:
    return DownloadStatus(
        torrent_hash="hash123",
        name="Album",
        state=state,
        progress=progress,
        download_rate=download_rate,
        save_path=save_path or Path("/tmp/downloads"),
    )


@pytest.fixture
def write_csv(tmp_path: Path) -> CsvWriter:
    """Return a helper that writes arbitrary CSV text to a temp file."""

    def _write(text: str, name: str = "playlist.csv", encoding: str = "utf-8") -> Path:
        path = tmp_path / name
        path.write_text(text, encoding=encoding)
        return path

    return _write

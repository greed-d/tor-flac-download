"""Core domain models shared by every flacdl subsystem.

These are deliberately dependency-light plain dataclasses rather than Pydantic
models: they describe immutable data as it flows from the CSV importer, through
the search/matching layer, into the download backends and the database. Only
*configuration* (user-authored input that needs rich validation) uses Pydantic.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

__all__ = [
    "MAX_RELEASE_YEAR",
    "MIN_RELEASE_YEAR",
    "PlaylistLoadResult",
    "SkippedRow",
    "TorrentResult",
    "Track",
    "TrackStatus",
    "deduplicate_tracks",
    "normalize_text",
]

MIN_RELEASE_YEAR = 1900
MAX_RELEASE_YEAR = 2199

#: Anything that is not an ASCII letter or digit acts as a word separator when
#: comparing names ("AC/DC" -> "ac dc", "Beyoncé" -> "beyonce").
_SEPARATORS = re.compile(r"[^0-9a-z]+")


def normalize_text(value: str, *, strip_diacritics: bool = True) -> str:
    """Normalise a string for similarity comparison and duplicate detection.

    Lower-cases, optionally folds accents, and reduces every run of
    non-alphanumeric characters to a single space.
    """
    if not value:
        return ""
    text = unicodedata.normalize("NFKD", value.casefold())
    if strip_diacritics:
        text = "".join(char for char in text if not unicodedata.combining(char))
    return " ".join(_SEPARATORS.sub(" ", text).split())


class TrackStatus(StrEnum):
    """Lifecycle of a single requested track."""

    PENDING = "pending"
    SEARCHING = "searching"
    MATCHED = "matched"
    DOWNLOADING = "downloading"
    COMPLETED = "completed"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"
    SKIPPED = "skipped"

    @property
    def is_terminal(self) -> bool:
        """Whether the track is in a final state that needs no further work."""
        return self in _TERMINAL_STATUSES


_TERMINAL_STATUSES = frozenset(
    {
        TrackStatus.COMPLETED,
        TrackStatus.UNAVAILABLE,
        TrackStatus.FAILED,
        TrackStatus.SKIPPED,
    }
)


@dataclass(frozen=True, slots=True)
class Track:
    """A single track requested by the playlist.

    Only ``title`` is mandatory; every other field is optional so that partial or
    malformed playlist metadata is still usable.
    """

    title: str
    artists: tuple[str, ...] = ()
    album: str | None = None
    album_artist: str | None = None
    duration_seconds: float | None = None
    release_year: int | None = None
    track_number: int | None = None
    disc_number: int | None = None
    spotify_id: str | None = None
    isrc: str | None = None
    #: 0-based position of the track in the source playlist, after de-duplication.
    playlist_index: int = 0
    #: 1-based line number in the source CSV (header counts as line 1).
    source_row: int = 0

    def __post_init__(self) -> None:
        title = self.title.strip()
        if not title:
            raise ValueError("track title must not be empty")
        object.__setattr__(self, "title", title)

        artists = tuple(
            cleaned
            for artist in self.artists
            if isinstance(artist, str) and (cleaned := artist.strip())
        )
        object.__setattr__(self, "artists", artists)

        for name in ("album", "album_artist", "spotify_id", "isrc"):
            value = getattr(self, name)
            if value is not None and not value.strip():
                object.__setattr__(self, name, None)

        if self.duration_seconds is not None and self.duration_seconds < 0:
            raise ValueError(f"invalid duration for {title!r}: {self.duration_seconds}")
        if self.duration_seconds is not None:
            object.__setattr__(self, "duration_seconds", round(self.duration_seconds, 3))
        if self.release_year is not None and not (
            MIN_RELEASE_YEAR <= self.release_year <= MAX_RELEASE_YEAR
        ):
            raise ValueError(f"implausible release year for {title!r}: {self.release_year}")
        for name in ("track_number", "disc_number"):
            value = getattr(self, name)
            if value is not None and value < 1:
                object.__setattr__(self, name, None)

    @property
    def artist(self) -> str:
        """All artists joined for display and search queries."""
        return "; ".join(self.artists) if self.artists else "Unknown Artist"

    @property
    def primary_artist(self) -> str:
        """The first (usually main) artist, or an empty string if unknown."""
        return self.artists[0] if self.artists else ""

    @property
    def dedup_key(self) -> str:
        """Stable identity used to recognise the same track across runs.

        Prefers the Spotify track id, which is exact, and falls back to normalised
        title/artist/album metadata for CSVs exported without ids.
        """
        if self.spotify_id:
            return f"spotify:{self.spotify_id}"
        parts = (self.title, self.primary_artist, self.album or "")
        return "meta:" + "|".join(normalize_text(part) for part in parts)

    @property
    def label(self) -> str:
        """Human-readable one-line description, e.g. ``Artist - Title``."""
        return f"{self.artist} - {self.title}"

    def describe(self) -> str:
        """Verbose description including album and year when known."""
        details = [self.artist, self.title]
        if self.album:
            details.append(
                f"({self.album}" + (f", {self.release_year})" if self.release_year else ")")
            )
        elif self.release_year:
            details.append(f"({self.release_year})")
        return " - ".join(details)


@dataclass(frozen=True, slots=True)
class TorrentResult:
    """A torrent listing returned by a search provider.

    Deliberately provider-agnostic: the matching layer and the download backends
    only ever see this shape, so swapping 1337x for another tracker later does not
    touch scoring or downloading.
    """

    name: str
    torrent_id: str
    seeders: int = 0
    leechers: int = 0
    size: str | None = None
    size_bytes: int | None = None
    uploader: str | None = None
    url: str | None = None
    source: str = "1337x"
    magnet_link: str | None = None
    #: Untouched provider payload, for debugging only.
    raw: Mapping[str, Any] = field(compare=False, repr=False, default_factory=dict)

    def __post_init__(self) -> None:
        name = self.name.strip()
        if not name:
            raise ValueError("torrent name must not be empty")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "torrent_id", str(self.torrent_id).strip())
        if self.seeders < 0 or self.leechers < 0:
            raise ValueError(f"invalid peer counts for {name!r}")

    @property
    def key(self) -> tuple[str, str]:
        """Identity of this listing, used to de-duplicate across queries."""
        return (self.source, self.torrent_id)

    @property
    def label(self) -> str:
        """``name`` plus the cheapest useful context."""
        details = []
        if self.size:
            details.append(self.size)
        details.append(f"{self.seeders} seeders")
        return f"{self.name} ({', '.join(details)})"


@dataclass(frozen=True, slots=True)
class SkippedRow:
    """A CSV row that was read but could not be turned into a :class:`Track`."""

    row_number: int
    reason: str
    raw: Mapping[str, str] = field(compare=False, repr=False, default_factory=dict)


@dataclass(frozen=True, slots=True)
class PlaylistLoadResult:
    """Outcome of loading a playlist source."""

    tracks: tuple[Track, ...] = ()
    skipped: tuple[SkippedRow, ...] = ()
    duplicate_count: int = 0
    source: Path | None = None
    columns: tuple[str, ...] = ()

    def __len__(self) -> int:
        return len(self.tracks)

    def __iter__(self) -> Iterator[Track]:
        return iter(self.tracks)

    @property
    def summary(self) -> str:
        """Short human-readable summary suitable for CLI output and logs."""
        parts = [f"{len(self.tracks)} track(s)"]
        if self.duplicate_count:
            parts.append(f"{self.duplicate_count} duplicate(s) skipped")
        if self.skipped:
            parts.append(f"{len(self.skipped)} unusable row(s)")
        return ", ".join(parts)


def deduplicate_tracks(tracks: Sequence[Track]) -> tuple[list[Track], int]:
    """Drop repeated tracks while preserving the original order.

    Returns the unique tracks (with ``playlist_index`` re-assigned so it stays
    contiguous) and the number of duplicates that were removed.
    """
    seen: set[str] = set()
    unique: list[Track] = []
    duplicates = 0
    for track in tracks:
        key = track.dedup_key
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        if track.playlist_index != len(unique):
            track = replace(track, playlist_index=len(unique))
        unique.append(track)
    return unique, duplicates

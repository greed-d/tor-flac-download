"""Find tracks that are already present in the output directory.

The database already prevents re-downloading tracks flacdl itself downloaded. This
covers the rest: music that was put there by another tool, or a library whose
database was deleted.

The directory is indexed **once per run** (lazily, on the first lookup) because
reading tags for thousands of files is far too slow to do per track. Lookups then
compare the requested artist/title (or, for untagged files, the file name) and the
duration, so a different edit of the same song is not mistaken for a duplicate.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from flacdl.errors import AudioError
from flacdl.metadata.audio import probe
from flacdl.models import Track, normalize_text

__all__ = ["OutputIndex"]

logger = logging.getLogger("flacdl.metadata.duplicates")

#: Extensions scanned when looking for existing tracks.
DEFAULT_PATTERNS: tuple[str, ...] = ("*.flac",)

#: Safety valve so a huge music collection cannot stall a run.
DEFAULT_MAX_ENTRIES = 20_000


@dataclass(frozen=True, slots=True)
class _Entry:
    path: Path
    title_key: str
    artist_key: str
    duration: float | None


def _keys_from_filename(path: Path) -> tuple[str, str]:
    """Best-effort artist/title from ``Artist - Title`` style file names."""
    stem = path.stem
    for separator in (" - ", " \u2013 "):
        if separator in stem:
            artist, _, title = stem.partition(separator)
            return normalize_text(title), normalize_text(artist)
    return normalize_text(stem), ""


class OutputIndex:
    """Lazy index of the audio files already in a directory."""

    def __init__(
        self,
        root: Path,
        *,
        patterns: tuple[str, ...] = DEFAULT_PATTERNS,
        max_entries: int = DEFAULT_MAX_ENTRIES,
    ) -> None:
        self.root = Path(root)
        self._patterns = patterns
        self._max_entries = max_entries
        self._built = False
        self._by_title: dict[tuple[str, str], list[_Entry]] = {}
        self._count = 0
        self._skipped = 0

    @property
    def indexed(self) -> int:
        """How many files the index knows about (after building)."""
        self._build()
        return self._count

    def find(self, track: Track, *, tolerance: float = 5.0) -> Path | None:
        """Return an existing file for ``track``, or ``None``."""
        self._build()
        candidates = self._by_title.get(
            (normalize_text(track.title), normalize_text(track.primary_artist)), []
        )
        if not candidates and track.primary_artist:
            # Untagged files are indexed under their file-name artist, which may be
            # empty; fall back to a title-only match.
            candidates = [
                entry
                for (title, _artist), entries in self._by_title.items()
                if title == normalize_text(track.title)
                for entry in entries
            ]
        for entry in candidates:
            if self._duration_matches(track, entry, tolerance):
                logger.info("found %s already on disk at %s", track.label, entry.path)
                return entry.path
        return None

    # -- internals --------------------------------------------------------------------
    @staticmethod
    def _duration_matches(track: Track, entry: _Entry, tolerance: float) -> bool:
        if track.duration_seconds is None or entry.duration is None:
            return True  # nothing to compare; the name already matched
        return abs(entry.duration - track.duration_seconds) <= tolerance

    def _build(self) -> None:
        if self._built:
            return
        self._built = True
        if not self.root.is_dir():
            return
        for pattern in self._patterns:
            for path in sorted(self.root.rglob(pattern)):
                if self._count >= self._max_entries:
                    logger.warning(
                        "stopping duplicate scan after %d files in %s",
                        self._max_entries,
                        self.root,
                    )
                    return
                entry = self._entry_for(path)
                if entry is None:
                    self._skipped += 1
                    continue
                self._by_title.setdefault((entry.title_key, entry.artist_key), []).append(entry)
                self._count += 1
        logger.debug(
            "indexed %d file(s) under %s (%d unreadable/skipped)",
            self._count,
            self.root,
            self._skipped,
        )

    @staticmethod
    def _entry_for(path: Path) -> _Entry | None:
        try:
            info = probe(path)
        except AudioError as exc:
            logger.debug("skipping %s during duplicate scan: %s", path, exc)
            return None
        title_key = normalize_text(info.title) if info.title else ""
        artist_key = normalize_text(info.artist) if info.artist else ""
        if not title_key:
            title_key, artist_key = _keys_from_filename(path)
        if not title_key:
            return None
        return _Entry(
            path=path, title_key=title_key, artist_key=artist_key, duration=info.duration_seconds
        )

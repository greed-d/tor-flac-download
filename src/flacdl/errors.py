"""Exception hierarchy for flacdl.

Every error that flacdl raises deliberately (i.e. that the CLI should render as a
readable message instead of a traceback) derives from :class:`FlacdlError`.
Unexpected exceptions are intentionally *not* wrapped, so that genuine bugs stay
visible in logs and tracebacks.
"""

from __future__ import annotations

__all__ = [
    "AudioError",
    "ConfigError",
    "DatabaseError",
    "DownloadError",
    "FlacdlError",
    "PlaylistImportError",
    "SearchError",
    "SearchUnavailableError",
]


class FlacdlError(Exception):
    """Base class for all expected, user-facing flacdl errors."""


class ConfigError(FlacdlError):
    """Raised when configuration cannot be read, parsed or validated."""


class AudioError(FlacdlError):
    """Raised when an audio file cannot be read or is not audio at all."""


class DatabaseError(FlacdlError):
    """Raised when the state database cannot be opened or updated."""


class PlaylistImportError(FlacdlError):
    """Raised when a playlist source (e.g. an Exportify CSV) cannot be read."""


class SearchError(FlacdlError):
    """Raised when a torrent search provider fails or times out."""


class SearchUnavailableError(SearchError):
    """The provider itself is unavailable (blocked, unreachable, out of retries).

    Distinct from :class:`SearchError` because it is not a property of one track:
    the current search run should stop instead of marking every remaining track as
    failed.
    """


class DownloadError(FlacdlError):
    """Raised when the BitTorrent backend cannot complete a download."""

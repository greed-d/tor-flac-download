"""Playlist source abstractions.

A playlist source turns some external file format into :class:`~flacdl.models.Track`
objects. Exportify CSV is the only implementation for now; the protocol keeps the
door open for Spotify JSON exports without touching the processing pipeline.
"""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar, Protocol, runtime_checkable

from flacdl.models import PlaylistLoadResult

__all__ = ["PlaylistSource"]


@runtime_checkable
class PlaylistSource(Protocol):
    """Structural interface implemented by every playlist importer."""

    name: ClassVar[str]

    def load(self, path: Path, *, deduplicate: bool = True) -> PlaylistLoadResult:
        """Read ``path`` and return the tracks it contains, in file order."""
        ...

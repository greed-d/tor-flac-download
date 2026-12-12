"""Built-in playlist importers."""

from __future__ import annotations

from flacdl.importers.base import PlaylistSource
from flacdl.importers.exportify import ExportifyCsvSource, load_playlist

__all__ = ["ExportifyCsvSource", "PlaylistSource", "get_source", "load_playlist"]

_SOURCES: dict[str, type[ExportifyCsvSource]] = {
    ExportifyCsvSource.name: ExportifyCsvSource,
}


def get_source(name: str = "exportify") -> PlaylistSource:
    """Instantiate a playlist source by name."""
    try:
        return _SOURCES[name.casefold()]()
    except KeyError:
        known = ", ".join(sorted(_SOURCES))
        raise ValueError(f"unknown playlist source {name!r}; known sources: {known}") from None

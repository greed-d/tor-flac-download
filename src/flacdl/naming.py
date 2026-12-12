"""Turn the ``[downloads.naming]`` template into concrete output paths.

Kept separate from the download machinery so the path rules are testable in
isolation, and deliberately conservative about data safety:

* values are sanitised for the local filesystem (``/`` inside an artist name must
  not invent a new directory level);
* segments may disappear entirely (a track with no album must not leave ``/`` holes
  or stray separators behind);
* an existing file is never overwritten — a ``(1)`` suffix is added instead.
"""

from __future__ import annotations

import re
from pathlib import Path

from flacdl.models import Track

__all__ = ["prune_empty_dirs", "render_output_path", "unique_path"]

#: Characters that are illegal (Windows) or dangerous (``/``, ``\``) in a filename.
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
#: Separator characters that look wrong at the edges of a rendered segment.
_EDGE = re.compile(r"^[\s._-]+|[\s._-]+$")


def _clean_segment(raw: str, *, sanitize: bool, max_length: int) -> str:
    text = _ILLEGAL.sub("_", raw) if sanitize else raw
    text = " ".join(text.split())
    text = _EDGE.sub("", text)
    if len(text) > max_length:
        text = text[:max_length].rstrip()
    return text


def render_output_path(
    track: Track,
    source: Path,
    *,
    template: str,
    sanitize: bool = True,
    max_segment_length: int = 180,
) -> Path:
    """Render ``template`` for ``track``, relative to the output directory.

    ``source`` provides the ``{ext}`` placeholder. Missing metadata renders as an
    empty string and the resulting empty segments are dropped. If the rendered
    path has no extension (the common case, since templates usually omit
    ``{ext}``), the source file's extension is appended.
    """
    values = {
        "artist": track.artist,
        "album_artist": track.album_artist or track.primary_artist,
        "album": track.album or "",
        "title": track.title,
        "track_number": f"{track.track_number:02d}" if track.track_number else "",
        "disc_number": str(track.disc_number) if track.disc_number else "",
        "year": str(track.release_year) if track.release_year else "",
        "isrc": track.isrc or "",
        "spotify_id": track.spotify_id or "",
        "ext": source.suffix.lower(),
    }
    if sanitize:
        # Sanitise values *before* formatting so a "/" inside an artist name cannot
        # turn into a directory separator when the template is split below.
        values = {key: _ILLEGAL.sub("_", value) for key, value in values.items()}
    try:
        rendered = template.format_map(values)
    except (KeyError, ValueError) as exc:  # pragma: no cover - config validation guards this
        raise ValueError(f"cannot render naming template {template!r}: {exc}") from exc

    segments = [
        segment
        for raw in rendered.replace("\\", "/").split("/")
        if (segment := _clean_segment(raw, sanitize=sanitize, max_length=max_segment_length))
    ]
    result = Path(*segments) if segments else Path("track")
    if not result.suffix:
        # Templates usually omit {ext}; a finished track must never lose its codec.
        result = result.with_suffix(source.suffix.lower())
    return result


def unique_path(path: Path) -> Path:
    """Return ``path``, or ``name (1).ext``/``name (2).ext`` if it already exists."""
    if not path.exists():
        return path
    for index in range(1, 1000):
        candidate = path.with_name(f"{path.stem} ({index}){path.suffix}")
        if not candidate.exists():
            return candidate
    raise OSError(f"cannot find a free filename next to {path}")


def prune_empty_dirs(start: Path, *, stop: Path) -> None:
    """Remove now-empty directories from ``start`` up to (not including) ``stop``."""
    current = start
    while current != stop and stop in current.parents:
        try:
            current.rmdir()
        except OSError:  # not empty, or not removable: nothing left to clean up
            return
        current = current.parent

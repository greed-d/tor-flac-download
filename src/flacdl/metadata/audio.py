"""Read-only inspection and validation of downloaded audio files.

Uses ``mutagen`` to answer the questions the pipeline actually asks:

* is this file really what we asked for (a readable FLAC)?
* does its duration match the Spotify metadata for the requested track?
* do its tags describe the requested track?

Nothing here modifies files: ``[metadata] preserve_original_tags`` defaults to true
and tag *writing* is deliberately not implemented.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import mutagen

from flacdl.errors import AudioError
from flacdl.models import Track
from flacdl.search.matcher import similarity

__all__ = ["AudioInfo", "Verification", "probe", "verify_file"]

logger = logging.getLogger("flacdl.metadata.audio")

#: Formats we treat as lossless when the format name says so.
_LOSSLESS_FORMATS = frozenset(
    {"FLAC", "WAVE", "AIFF", "WavPack", "Monkey's Audio", "DSF", "DSDIFF"}
)

#: A duration difference at least this large is reported even when it is inside the
#: configured tolerance, because it usually means the wrong edit/version.
_SUSPICIOUS_SECONDS = 20.0

#: Tag similarity below this is reported (the file may be a differently tagged copy).
_TAG_MATCH_THRESHOLD = 0.6


@dataclass(frozen=True, slots=True)
class AudioInfo:
    """What could be read from an audio file."""

    path: Path
    format: str
    duration_seconds: float | None = None
    sample_rate: int | None = None
    bits_per_sample: int | None = None
    channels: int | None = None
    bitrate: int | None = None
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    date: str | None = None
    track_number: str | None = None
    tags_present: bool = False

    @property
    def is_flac(self) -> bool:
        return self.format.upper() == "FLAC"

    @property
    def is_lossless(self) -> bool:
        return self.is_flac or self.format in _LOSSLESS_FORMATS

    @property
    def label(self) -> str:
        """One-line technical description, e.g. ``FLAC 44.1 kHz 16-bit stereo``."""
        parts = [self.format]
        if self.sample_rate:
            parts.append(f"{self.sample_rate / 1000:g} kHz")
        if self.bits_per_sample:
            parts.append(f"{self.bits_per_sample}-bit")
        if self.channels:
            parts.append({1: "mono", 2: "stereo"}.get(self.channels, f"{self.channels} ch"))
        if self.duration_seconds is not None:
            parts.append(f"{self.duration_seconds:.1f} s")
        return " ".join(parts)


@dataclass(frozen=True, slots=True)
class Verification:
    """Outcome of validating one file against the requested track."""

    path: Path
    info: AudioInfo | None = None
    #: Problems that mean the file is not usable.
    issues: tuple[str, ...] = ()
    #: Suspicious but usable findings (duration/tag mismatches).
    warnings: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.issues

    @property
    def summary(self) -> str:
        if self.info is None:
            return "; ".join(self.issues) or "unreadable"
        details = self.info.label
        if self.issues:
            return f"{details} — {'; '.join(self.issues)}"
        if self.warnings:
            return f"{details} — flagged: {'; '.join(self.warnings)}"
        return details


def _first(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, list) and value:
        return str(value[0]).strip() or None
    text = str(value).strip()
    return text or None


def probe(path: Path | str) -> AudioInfo:
    """Read technical metadata from ``path``.

    Raises :class:`~flacdl.errors.AudioError` when the file is missing, unreadable
    or not audio mutagen recognises.
    """
    target = Path(path)
    if not target.is_file():
        raise AudioError(f"file not found: {target}")
    try:
        audio = mutagen.File(target)
    except mutagen.MutagenError as exc:
        raise AudioError(f"cannot read {target}: {exc}") from exc
    if audio is None:
        raise AudioError(f"not a recognised audio file: {target}")

    info = audio.info
    tags = audio.tags or {}
    values = {str(key).lower(): value for key, value in tags.items()}
    return AudioInfo(
        path=target,
        format=type(audio).__name__,
        duration_seconds=float(info.length) if getattr(info, "length", None) else None,
        sample_rate=getattr(info, "sample_rate", None),
        bits_per_sample=getattr(info, "bits_per_sample", None),
        channels=getattr(info, "channels", None),
        bitrate=getattr(info, "bitrate", None),
        title=_first(values.get("title")),
        artist=_first(values.get("artist")),
        album=_first(values.get("album")),
        date=_first(values.get("date")),
        track_number=_first(values.get("tracknumber")),
        tags_present=bool(tags),
    )


def verify_file(
    path: Path | str,
    *,
    track: Track | None = None,
    tolerance: float = 5.0,
    require_flac: bool = True,
) -> Verification:
    """Check that a downloaded file is a usable FLAC for ``track``.

    Issues make a file unusable (wrong codec, corrupt); warnings flag files that are
    usable but suspicious (duration or tags do not match the request).
    """
    target = Path(path)
    try:
        info = probe(target)
    except AudioError as exc:
        return Verification(path=target, issues=(str(exc),))

    issues: list[str] = []
    warnings: list[str] = []

    if require_flac and not info.is_flac:
        issues.append(f"not a FLAC file (mutagen reports {info.format})")
    if info.duration_seconds is None:
        warnings.append("duration could not be determined")

    if track is not None:
        expected = track.duration_seconds
        actual = info.duration_seconds
        if expected and actual:
            difference = abs(actual - expected)
            if difference > tolerance:
                warnings.append(
                    f"duration differs by {difference:.1f}s "
                    f"(expected {expected:.1f}s, got {actual:.1f}s)"
                )
            elif difference >= _SUSPICIOUS_SECONDS:  # pragma: no cover - tolerance wins
                warnings.append(f"duration differs by {difference:.1f}s")
        if info.tags_present:
            title_match = similarity(track.title, info.title or info.path.stem)
            artist_match = (
                similarity(track.primary_artist, info.artist or "")
                if track.primary_artist and info.artist
                else 1.0
            )
            if title_match < _TAG_MATCH_THRESHOLD or artist_match < _TAG_MATCH_THRESHOLD:
                warnings.append(
                    f"tags do not match the request "
                    f"(file: {info.artist or '?'} - {info.title or '?'})"
                )

    return Verification(path=target, info=info, issues=tuple(issues), warnings=tuple(warnings))

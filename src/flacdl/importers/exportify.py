"""Exportify CSV importer.

Exportify (https://exportify.net) writes a Spotify playlist as a CSV whose exact
column set has changed over time — audio-feature columns appeared, disappeared and
came back, and the quoting of names like ``Artist Name(s)`` varies. Rather than
hard-coding one revision, headers are normalised and matched against a table of
aliases, so older and newer exports (and hand-edited files) all work.

Robustness rules:
* A row without a usable track name is recorded in ``skipped`` instead of aborting.
* Unparsable numbers become ``None`` rather than raising.
* Duplicates are dropped while preserving playlist order.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import ClassVar, Final, Literal

from flacdl.errors import PlaylistImportError
from flacdl.models import (
    MAX_RELEASE_YEAR,
    MIN_RELEASE_YEAR,
    PlaylistLoadResult,
    SkippedRow,
    Track,
    deduplicate_tracks,
)

__all__ = [
    "ExportifyCsvSource",
    "load_playlist",
    "parse_duration",
    "parse_release_year",
    "parse_spotify_id",
]

#: How the duration column should be interpreted.
DurationUnit = Literal["ms", "seconds", "auto"]

_NON_ALNUM = re.compile(r"[^0-9a-z]+")
_FIRST_INT = re.compile(r"\d+")
_FOUR_DIGITS = re.compile(r"(?<!\d)(\d{4})(?!\d)")
_SPOTIFY_URI = re.compile(r"^spotify:track:(?P<id>[A-Za-z0-9]+)$")

#: Encodings tried in order when decoding the CSV bytes.
_ENCODINGS: Final[tuple[str, ...]] = ("utf-8-sig", "utf-8", "cp1252", "latin-1")


def _normalise_header(value: str) -> str:
    """``"Duration (ms)"`` -> ``"duration ms"``."""
    return " ".join(_NON_ALNUM.sub(" ", value.casefold()).split())


#: Canonical field -> accepted (already normalised) header spellings.
_FIELD_ALIASES: Final[Mapping[str, tuple[str, ...]]] = {
    "title": ("track name", "name", "title", "song name", "song", "track"),
    "artists": ("artist name s", "artist names", "artist name", "artists", "artist"),
    "album": ("album name", "album"),
    "album_artist": ("album artist s", "album artist", "album artists"),
    "release_date": ("release date", "release year", "year", "date"),
    "duration": (
        "duration ms",
        "duration milliseconds",
        "duration",
        "duration seconds",
        "duration sec",
        "track duration",
        "length",
        "length ms",
    ),
    "track_number": ("track number", "track no", "track num", "tracknumber"),
    "disc_number": ("disc number", "disc no", "disc num", "discnumber"),
    "spotify_id": ("spotify track id", "track id", "spotify id", "track uri", "spotify uri", "uri"),
    "isrc": ("isrc", "isrc code"),
}


def _clean(value: str | None) -> str | None:
    """Strip a cell and treat blank/None as missing."""
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def split_artists(value: str | None) -> tuple[str, ...]:
    """Split an Exportify ``Artist Name(s)`` cell into individual artists.

    Exportify joins multiple artists with ``;``. Commas are *not* separators
    because artist names legitimately contain them (``"Earth, Wind & Fire"``).
    """
    cleaned = _clean(value)
    if cleaned is None:
        return ()
    parts = [part.strip() for part in re.split(r"[;|]", cleaned)]
    return tuple(part for part in parts if part)


def parse_duration(raw: str | None, unit: DurationUnit = "auto") -> float | None:
    """Parse a duration cell into seconds.

    Accepts plain numbers (with ``unit`` telling us the scale), ``m:ss`` and
    ``h:mm:ss`` clock notation. Returns ``None`` for anything unusable.

    With ``unit="auto"`` a whole number of 1000 or more is assumed to be
    milliseconds, matching Exportify's default ``Duration (ms)`` column.
    """
    value = _clean(raw)
    if value is None:
        return None

    if ":" in value:
        return _parse_clock(value)

    try:
        number = float(value.replace(",", "."))
    except ValueError:
        return None
    if number < 0:
        return None

    if unit == "ms":
        return round(number / 1000.0, 3)
    if unit == "seconds":
        return round(number, 3)
    if number >= 1000 and number.is_integer():
        return round(number / 1000.0, 3)
    return round(number, 3)


def _parse_clock(value: str) -> float | None:
    parts = value.split(":")
    if not 2 <= len(parts) <= 3:
        return None
    try:
        numbers = [float(part.strip()) for part in parts]
    except ValueError:
        return None
    if any(number < 0 for number in numbers):
        return None
    seconds = 0.0
    for number in numbers:
        seconds = seconds * 60.0 + number
    return round(seconds, 3)


def parse_release_year(raw: str | None) -> int | None:
    """Extract a four-digit year from a release date cell (``2019-05-17`` -> 2019)."""
    value = _clean(raw)
    if value is None:
        return None
    match = _FOUR_DIGITS.search(value)
    if match is None:
        return None
    year = int(match.group(1))
    return year if MIN_RELEASE_YEAR <= year <= MAX_RELEASE_YEAR else None


def parse_int(raw: str | None) -> int | None:
    """Parse the first integer in a cell (``"3/12"`` -> 3)."""
    value = _clean(raw)
    if value is None:
        return None
    match = _FIRST_INT.search(value)
    return int(match.group()) if match else None


def parse_spotify_id(raw: str | None) -> str | None:
    """Extract a bare Spotify track id from an id or URI cell."""
    value = _clean(raw)
    if value is None:
        return None
    match = _SPOTIFY_URI.match(value)
    if match is not None:
        return match.group("id")
    if value.startswith("spotify:"):
        return value.rsplit(":", 1)[-1] or None
    return value


def _decode(data: bytes, *, encoding: str | None, source: Path) -> str:
    if encoding is not None:
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError) as exc:
            raise PlaylistImportError(
                f"{source}: cannot decode using encoding {encoding!r}: {exc}"
            ) from exc
    for candidate in _ENCODINGS:
        try:
            return data.decode(candidate)
        except UnicodeDecodeError:
            continue
    # ``latin-1`` decodes any byte sequence, so this is unreachable in practice.
    raise PlaylistImportError(f"{source}: unable to determine the file encoding")


def _map_columns(fieldnames: Sequence[str]) -> dict[str, str]:
    """Map canonical field names to the actual header spellings present.

    Aliases are consulted in their declared order, so an explicit
    ``Spotify Track ID`` column wins over the ``Track URI`` column (which contains a
    ``spotify:track:`` URI) regardless of which appears first in the file.
    """
    normalised: dict[str, str] = {}
    for header in fieldnames:
        if not header or not header.strip():
            continue
        normalised.setdefault(_normalise_header(header), header)

    mapping: dict[str, str] = {}
    for canonical, aliases in _FIELD_ALIASES.items():
        for alias in aliases:
            if alias in normalised:
                mapping[canonical] = normalised[alias]
                break
    return mapping


def _duration_unit(header: str) -> DurationUnit:
    tokens = _normalise_header(header).split()
    if "ms" in tokens or "milliseconds" in tokens:
        return "ms"
    if "sec" in tokens or "seconds" in tokens:
        return "seconds"
    return "auto"


def _is_blank_row(row: Mapping[str | None, str | None]) -> bool:
    """Whether every cell is empty.

    Blank lines (and lines consisting only of separators) are ignored silently; a
    row that has *some* content but no track name is reported as unusable instead.
    """
    return all(not (value or "").strip() for value in row.values())


def _build_track(
    row: Mapping[str | None, str | None],
    columns: Mapping[str, str],
    *,
    duration_unit: DurationUnit,
    playlist_index: int,
    row_number: int,
) -> Track:
    def cell(field: str) -> str | None:
        header = columns.get(field)
        return None if header is None else row.get(header)

    title = _clean(cell("title"))
    if title is None:
        raise ValueError("missing track name")

    return Track(
        title=title,
        artists=split_artists(cell("artists")),
        album=_clean(cell("album")),
        album_artist=_clean(cell("album_artist")),
        duration_seconds=parse_duration(cell("duration"), duration_unit),
        release_year=parse_release_year(cell("release_date")),
        track_number=parse_int(cell("track_number")),
        disc_number=parse_int(cell("disc_number")),
        spotify_id=parse_spotify_id(cell("spotify_id")),
        isrc=_clean(cell("isrc")),
        playlist_index=playlist_index,
        source_row=row_number,
    )


def load_playlist(
    path: Path | str,
    *,
    deduplicate: bool = True,
    encoding: str | None = None,
) -> PlaylistLoadResult:
    """Load an Exportify CSV into :class:`~flacdl.models.PlaylistLoadResult`.

    Raises :class:`~flacdl.errors.PlaylistImportError` when the file is missing,
    empty, undecodable, or does not contain a track-name column. Recoverable
    per-row problems are reported in ``result.skipped`` instead.
    """
    source = Path(path).expanduser()
    try:
        data = source.read_bytes()
    except FileNotFoundError as exc:
        raise PlaylistImportError(f"playlist CSV not found: {source}") from exc
    except IsADirectoryError as exc:
        raise PlaylistImportError(f"playlist path is a directory: {source}") from exc
    except OSError as exc:
        raise PlaylistImportError(f"cannot read {source}: {exc}") from exc

    if not data.strip():
        raise PlaylistImportError(f"playlist CSV is empty: {source}")

    text = _decode(data, encoding=encoding, source=source)
    reader = csv.DictReader(io.StringIO(text, newline=""))
    fieldnames = [name for name in (reader.fieldnames or []) if name and name.strip()]
    if not fieldnames:
        raise PlaylistImportError(f"{source}: no header row found")

    columns = _map_columns(fieldnames)
    if "title" not in columns:
        raise PlaylistImportError(
            f"{source}: no track-name column found (headers: {', '.join(fieldnames)})"
        )

    duration_header = columns.get("duration")
    duration_unit: DurationUnit = _duration_unit(duration_header) if duration_header else "auto"

    tracks: list[Track] = []
    skipped: list[SkippedRow] = []
    data_rows = 0
    try:
        for row in reader:
            if _is_blank_row(row):
                continue
            data_rows += 1
            row_number = reader.line_num
            raw = {k: v for k, v in row.items() if k and isinstance(v, str)}
            try:
                track = _build_track(
                    row,
                    columns,
                    duration_unit=duration_unit,
                    playlist_index=len(tracks),
                    row_number=row_number,
                )
            except ValueError as exc:
                skipped.append(SkippedRow(row_number=row_number, reason=str(exc), raw=raw))
                continue
            tracks.append(track)
    except csv.Error as exc:
        raise PlaylistImportError(
            f"{source}: malformed CSV near line {reader.line_num}: {exc}"
        ) from exc

    if data_rows == 0:
        raise PlaylistImportError(f"{source}: no data rows found")

    duplicate_count = 0
    if deduplicate:
        tracks, duplicate_count = deduplicate_tracks(tracks)

    return PlaylistLoadResult(
        tracks=tuple(tracks),
        skipped=tuple(skipped),
        duplicate_count=duplicate_count,
        source=source,
        columns=tuple(fieldnames),
    )


class ExportifyCsvSource:
    """Playlist source for Exportify CSV exports."""

    name: ClassVar[str] = "exportify"

    def load(self, path: Path, *, deduplicate: bool = True) -> PlaylistLoadResult:
        """See :func:`load_playlist`."""
        return load_playlist(path, deduplicate=deduplicate)

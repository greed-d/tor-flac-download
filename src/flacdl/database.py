"""SQLite state store: what has been processed, downloaded, or failed.

One row per track, keyed by the same identity the playlist importer uses
(Spotify id, or normalised title/artist/album). That gives three behaviours the CLI
relies on:

* ``flacdl run`` skips tracks already ``completed`` — resuming after an interrupt,
  or re-running a playlist, never downloads the same track twice;
* ``flacdl status`` reports the whole library;
* ``flacdl retry`` reloads the ``unavailable``/``failed`` rows as tracks and runs
  them again, without needing the original CSV.

Timestamps are UTC ISO-8601 strings; ``attempts`` counts how many times a track has
been recorded, so repeated retries are visible.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from flacdl.errors import DatabaseError
from flacdl.models import Track, TrackStatus

__all__ = ["Library", "TrackRecord"]

logger = logging.getLogger("flacdl.database")

_SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    dedup_key         TEXT PRIMARY KEY,
    title             TEXT NOT NULL,
    artists           TEXT NOT NULL DEFAULT '[]',
    album             TEXT,
    release_year      INTEGER,
    duration_seconds  REAL,
    spotify_id        TEXT,
    status            TEXT NOT NULL,
    torrent_name      TEXT,
    torrent_id        TEXT,
    torrent_source    TEXT,
    confidence        REAL,
    output_path       TEXT,
    message           TEXT NOT NULL DEFAULT '',
    attempts          INTEGER NOT NULL DEFAULT 0,
    first_seen        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    downloaded_at     TEXT
);
CREATE INDEX IF NOT EXISTS tracks_status_idx ON tracks(status);
"""

#: Statuses that mean "nothing more to do" for a normal run.
SETTLED_STATUSES: frozenset[TrackStatus] = frozenset(
    {TrackStatus.COMPLETED, TrackStatus.UNAVAILABLE, TrackStatus.FAILED}
)
#: Statuses worth retrying.
RETRYABLE_STATUSES: tuple[TrackStatus, ...] = (TrackStatus.UNAVAILABLE, TrackStatus.FAILED)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _as_status(value: str) -> TrackStatus:
    try:
        return TrackStatus(value)
    except ValueError:  # pragma: no cover - only if the DB was edited by hand
        logger.warning("unknown status %r in database; treating as failed", value)
        return TrackStatus.FAILED


@dataclass(frozen=True, slots=True)
class TrackRecord:
    """One persisted track and the outcome of its last attempt."""

    dedup_key: str
    title: str
    artists: tuple[str, ...]
    album: str | None
    release_year: int | None
    duration_seconds: float | None
    spotify_id: str | None
    status: TrackStatus
    torrent_name: str | None
    torrent_id: str | None
    torrent_source: str | None
    confidence: float | None
    output_path: Path | None
    message: str
    attempts: int
    first_seen: str
    updated_at: str
    downloaded_at: str | None

    def to_track(self) -> Track:
        """Rebuild the domain track so it can be searched again."""
        return Track(
            title=self.title,
            artists=self.artists,
            album=self.album,
            release_year=self.release_year,
            duration_seconds=self.duration_seconds,
            spotify_id=self.spotify_id,
        )


class Library:
    """Thin, synchronous wrapper around the SQLite state database."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).expanduser()
        try:
            if str(self.path) != ":memory:":
                self.path.parent.mkdir(parents=True, exist_ok=True)
            self._connection = sqlite3.connect(self.path, timeout=10)
        except (OSError, sqlite3.Error) as exc:
            raise DatabaseError(f"cannot open database {self.path}: {exc}") from exc
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=NORMAL")
        try:
            self._migrate()
        except Exception:
            # Do not leak an open handle when initialisation fails (e.g. a database
            # created by a newer version); it would be finalised at an arbitrary time.
            self._connection.close()
            raise

    # -- lifecycle --------------------------------------------------------------------
    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> Library:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _migrate(self) -> None:
        try:
            version = int(self._connection.execute("PRAGMA user_version").fetchone()[0])
            if version > _SCHEMA_VERSION:
                raise DatabaseError(
                    f"{self.path} was created by a newer flacdl "
                    f"(schema {version} > {_SCHEMA_VERSION})"
                )
            if version < _SCHEMA_VERSION:
                self._connection.executescript(_SCHEMA)
                self._connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
                self._connection.commit()
        except sqlite3.Error as exc:
            raise DatabaseError(f"cannot initialise database {self.path}: {exc}") from exc

    # -- writes -----------------------------------------------------------------------
    def record(
        self,
        track: Track,
        *,
        status: TrackStatus,
        torrent_name: str | None = None,
        torrent_id: str | None = None,
        torrent_source: str | None = None,
        confidence: float | None = None,
        output_path: Path | None = None,
        message: str = "",
    ) -> TrackRecord | None:
        """Insert or update the outcome of one attempt on ``track``."""
        if status not in SETTLED_STATUSES:
            raise ValueError(f"only settled statuses are persisted, got {status}")

        now = _now()
        downloaded_at = now if status is TrackStatus.COMPLETED else None
        try:
            self._connection.execute(
                """
                INSERT INTO tracks (
                    dedup_key, title, artists, album, release_year, duration_seconds,
                    spotify_id, status, torrent_name, torrent_id, torrent_source,
                    confidence, output_path, message, attempts, first_seen, updated_at,
                    downloaded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                ON CONFLICT(dedup_key) DO UPDATE SET
                    title = excluded.title,
                    artists = excluded.artists,
                    album = excluded.album,
                    release_year = excluded.release_year,
                    duration_seconds = excluded.duration_seconds,
                    spotify_id = excluded.spotify_id,
                    status = excluded.status,
                    torrent_name = excluded.torrent_name,
                    torrent_id = excluded.torrent_id,
                    torrent_source = excluded.torrent_source,
                    confidence = excluded.confidence,
                    output_path = excluded.output_path,
                    message = excluded.message,
                    attempts = tracks.attempts + 1,
                    updated_at = excluded.updated_at,
                    downloaded_at = COALESCE(excluded.downloaded_at, tracks.downloaded_at)
                """,
                (
                    track.dedup_key,
                    track.title,
                    json.dumps(list(track.artists)),
                    track.album,
                    track.release_year,
                    track.duration_seconds,
                    track.spotify_id,
                    status.value,
                    torrent_name,
                    torrent_id,
                    torrent_source,
                    confidence,
                    str(output_path) if output_path is not None else None,
                    message,
                    now,
                    now,
                    downloaded_at,
                ),
            )
            self._connection.commit()
        except sqlite3.Error as exc:
            raise DatabaseError(f"cannot record {track.label!r}: {exc}") from exc
        return self.get(track)

    # -- reads ------------------------------------------------------------------------
    def get(self, track: Track) -> TrackRecord | None:
        row = self._connection.execute(
            "SELECT * FROM tracks WHERE dedup_key = ?", (track.dedup_key,)
        ).fetchone()
        return self._record_from_row(row) if row is not None else None

    def is_completed(self, track: Track) -> bool:
        """Whether this track was already downloaded (used to resume runs)."""
        row = self._connection.execute(
            "SELECT status FROM tracks WHERE dedup_key = ?", (track.dedup_key,)
        ).fetchone()
        return row is not None and row["status"] == TrackStatus.COMPLETED.value

    def records(
        self,
        statuses: Iterable[TrackStatus] | None = None,
        *,
        limit: int | None = None,
    ) -> list[TrackRecord]:
        """Most recently updated first, optionally filtered by status."""
        status_list = [status.value for status in statuses] if statuses is not None else []
        query = "SELECT * FROM tracks"
        params: list[object] = []
        if status_list:
            placeholders = ", ".join("?" for _ in status_list)
            query += f" WHERE status IN ({placeholders})"
            params.extend(status_list)
        query += " ORDER BY updated_at DESC, title COLLATE NOCASE"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        rows = self._connection.execute(query, params).fetchall()
        return [self._record_from_row(row) for row in rows]

    def counts(self) -> dict[TrackStatus, int]:
        rows = self._connection.execute(
            "SELECT status, COUNT(*) AS total FROM tracks GROUP BY status"
        ).fetchall()
        counts = dict.fromkeys(TrackStatus, 0)
        for row in rows:
            counts[_as_status(row["status"])] = int(row["total"])
        return counts

    def retryable_tracks(self, statuses: Sequence[TrackStatus] = RETRYABLE_STATUSES) -> list[Track]:
        """Tracks that previously failed or were unavailable, newest first."""
        return [record.to_track() for record in self.records(statuses)]

    # -- internals --------------------------------------------------------------------
    @staticmethod
    def _record_from_row(row: sqlite3.Row) -> TrackRecord:
        artists = row["artists"]
        try:
            parsed = tuple(str(name) for name in json.loads(artists)) if artists else ()
        except (TypeError, ValueError):  # pragma: no cover - hand-edited DB
            parsed = tuple(part.strip() for part in str(artists).split(";") if part.strip())
        output = row["output_path"]
        return TrackRecord(
            dedup_key=str(row["dedup_key"]),
            title=str(row["title"]),
            artists=parsed,
            album=row["album"],
            release_year=row["release_year"],
            duration_seconds=row["duration_seconds"],
            spotify_id=row["spotify_id"],
            status=_as_status(str(row["status"])),
            torrent_name=row["torrent_name"],
            torrent_id=row["torrent_id"],
            torrent_source=row["torrent_source"],
            confidence=row["confidence"],
            output_path=Path(output) if output else None,
            message=str(row["message"] or ""),
            attempts=int(row["attempts"]),
            first_seen=str(row["first_seen"]),
            updated_at=str(row["updated_at"]),
            downloaded_at=row["downloaded_at"],
        )

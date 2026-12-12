"""Run manifests.

A run can leave a machine-readable record of what happened — useful for scripts, for
reviewing a batch later, or for feeding another tool. The format is chosen by the
file extension (``.json``, ``.jsonl``, ``.csv``), so the flag stays a single path.
"""

from __future__ import annotations

import csv
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from flacdl.errors import FlacdlError
from flacdl.models import TrackStatus
from flacdl.services.processor import TrackOutcome

__all__ = ["ManifestError", "build_manifest", "write_manifest"]

logger = logging.getLogger("flacdl.report")

_CSV_COLUMNS = (
    "index",
    "artist",
    "title",
    "album",
    "release_year",
    "status",
    "confidence",
    "torrent",
    "torrent_id",
    "source",
    "output_path",
    "message",
    "warning",
)


class ManifestError(FlacdlError):
    """Raised when a manifest cannot be written."""


@dataclass(frozen=True, slots=True)
class _Row:
    index: int
    track: str
    artist: str
    title: str
    album: str
    release_year: int | None
    status: str
    confidence: float | None
    torrent: str
    torrent_id: str
    source: str
    output_path: str
    message: str
    warning: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "artist": self.artist,
            "title": self.title,
            "album": self.album,
            "release_year": self.release_year,
            "status": self.status,
            "confidence": self.confidence,
            "torrent": self.torrent,
            "torrent_id": self.torrent_id,
            "source": self.source,
            "output_path": self.output_path,
            "message": self.message,
            "warning": self.warning,
        }


def _rows(outcomes: Sequence[TrackOutcome]) -> list[_Row]:
    rows: list[_Row] = []
    for index, outcome in enumerate(outcomes, start=1):
        track = outcome.track
        chosen = outcome.winner
        rows.append(
            _Row(
                index=index,
                track=track.label,
                artist=track.artist,
                title=track.title,
                album=track.album or "",
                release_year=track.release_year,
                status=str(outcome.status),
                confidence=round(outcome.confidence, 2) if outcome.confidence else None,
                torrent=chosen.result.name if chosen is not None else "",
                torrent_id=chosen.result.torrent_id if chosen is not None else "",
                source=chosen.result.source if chosen is not None else "",
                output_path=str(outcome.path) if outcome.path is not None else "",
                message=outcome.message,
                warning=outcome.warning,
            )
        )
    return rows


def build_manifest(
    outcomes: Sequence[TrackOutcome], *, generated_at: str | None = None
) -> dict[str, Any]:
    """Structured manifest data (the JSON shape)."""
    rows = _rows(outcomes)
    summary = {
        "total": len(rows),
        "downloaded": sum(1 for row in rows if row.status == TrackStatus.COMPLETED.value),
        "matched": sum(1 for row in rows if row.status == TrackStatus.MATCHED.value),
        "unavailable": sum(1 for row in rows if row.status == TrackStatus.UNAVAILABLE.value),
        "failed": sum(1 for row in rows if row.status == TrackStatus.FAILED.value),
        "skipped": sum(1 for row in rows if row.status == TrackStatus.SKIPPED.value),
    }
    return {
        "generated_at": generated_at or datetime.now(UTC).isoformat(timespec="seconds"),
        "summary": summary,
        "tracks": [row.as_dict() for row in rows],
    }


def write_manifest(
    path: Path | str,
    outcomes: Sequence[TrackOutcome],
    *,
    generated_at: str | None = None,
) -> Path:
    """Write a manifest, choosing the format from the file extension."""
    target = Path(path).expanduser()
    suffix = target.suffix.lower()
    rows = _rows(outcomes)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if suffix == ".csv":
            with target.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(
                    handle, fieldnames=list(_CSV_COLUMNS), extrasaction="ignore"
                )
                writer.writeheader()
                for row in rows:
                    writer.writerow(row.as_dict())
        elif suffix == ".jsonl":
            with target.open("w", encoding="utf-8") as handle:
                for row in rows:
                    handle.write(json.dumps(row.as_dict(), ensure_ascii=False) + "\n")
        elif suffix in ("", ".json"):
            if not suffix:
                target = target.with_suffix(".json")
            target.write_text(
                json.dumps(
                    build_manifest(outcomes, generated_at=generated_at),
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
        else:
            raise ManifestError(
                f"unsupported manifest format {suffix!r}; use .json, .jsonl or .csv"
            )
    except OSError as exc:
        raise ManifestError(f"cannot write manifest {target}: {exc}") from exc

    logger.info("wrote manifest with %d row(s) to %s", len(rows), target)
    return target

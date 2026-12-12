"""Tests for the run manifest."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from flacdl.errors import FlacdlError
from flacdl.models import TorrentResult, Track, TrackStatus
from flacdl.report import build_manifest, write_manifest
from flacdl.search.matcher import decide
from flacdl.services import TrackOutcome

TRACK = Track(
    title="Halo",
    artists=("Beyoncé",),
    album="I Am... Sasha Fierce",
    release_year=2008,
    duration_seconds=261.0,
)
RESULT = TorrentResult(
    name="Beyonce - I Am... Sasha Fierce (2008) [FLAC]",
    torrent_id="abc123",
    seeders=40,
    source="1337x",
)
DECISION = decide(TRACK, [RESULT], options=None)


def outcomes() -> tuple[TrackOutcome, ...]:
    other = Track(title="Happy", artists=("Pharrell Williams",))
    return (
        TrackOutcome(
            TRACK,
            TrackStatus.COMPLETED,
            DECISION,
            path=Path("/music/Beyoncé/03 - Halo.flac"),
            message="downloaded in 4s",
        ),
        TrackOutcome(other, TrackStatus.UNAVAILABLE, decision=None, message="no search results"),
        TrackOutcome(
            Track(title="Maniac", artists=("Conan Gray",)),
            TrackStatus.FAILED,
            decision=None,
            message="download failed: stalled",
        ),
    )


def test_json_manifest_has_summary_and_rows(tmp_path: Path) -> None:
    target = write_manifest(tmp_path / "report.json", outcomes())

    payload = json.loads(target.read_text(encoding="utf-8"))

    assert payload["summary"] == {
        "total": 3,
        "downloaded": 1,
        "matched": 0,
        "unavailable": 1,
        "failed": 1,
        "skipped": 0,
    }
    first = payload["tracks"][0]
    assert first["artist"] == "Beyoncé"
    assert first["title"] == "Halo"
    assert first["status"] == "completed"
    assert first["torrent"] == RESULT.name
    assert first["torrent_id"] == "abc123"
    assert first["source"] == "1337x"
    assert first["output_path"].endswith("03 - Halo.flac")
    assert payload["tracks"][1]["status"] == "unavailable"
    assert payload["generated_at"]


def test_json_manifest_includes_warnings(tmp_path: Path) -> None:
    outcome = TrackOutcome(
        TRACK,
        TrackStatus.COMPLETED,
        DECISION,
        path=Path("/music/Halo.flac"),
        warning="duration differs by 30.0s",
    )

    payload = json.loads(
        write_manifest(tmp_path / "report.json", [outcome]).read_text(encoding="utf-8")
    )

    assert "duration differs" in payload["tracks"][0]["warning"]


def test_csv_manifest(tmp_path: Path) -> None:
    target = write_manifest(tmp_path / "report.csv", outcomes())

    with target.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == 3
    assert rows[0]["title"] == "Halo"
    assert rows[0]["status"] == "completed"
    assert rows[2]["message"] == "download failed: stalled"


def test_jsonl_manifest(tmp_path: Path) -> None:
    target = write_manifest(tmp_path / "report.jsonl", outcomes())

    lines = target.read_text(encoding="utf-8").strip().splitlines()

    assert len(lines) == 3
    assert json.loads(lines[0])["title"] == "Halo"


def test_missing_extension_defaults_to_json(tmp_path: Path) -> None:
    target = write_manifest(tmp_path / "report", outcomes())

    assert target.suffix == ".json"
    assert json.loads(target.read_text(encoding="utf-8"))["summary"]["total"] == 3


def test_unsupported_extension_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(FlacdlError, match="unsupported manifest format"):
        write_manifest(tmp_path / "report.xml", outcomes())


def test_unwritable_target_is_reported(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")

    with pytest.raises(FlacdlError, match="cannot write manifest"):
        write_manifest(blocker / "report.json", outcomes())


def test_build_manifest_reports_the_chosen_candidate(tmp_path: Path) -> None:
    alternative = TorrentResult(
        name="Beyonce - Halo [FLAC] [Single]", torrent_id="single", seeders=9
    )
    decision = decide(TRACK, [RESULT, alternative])
    chosen = decision.candidates[1]
    outcome = TrackOutcome(
        TRACK, TrackStatus.COMPLETED, decision, chosen=chosen, path=Path("/music/Halo.flac")
    )

    payload = build_manifest([outcome])

    assert payload["tracks"][0]["torrent_id"] == chosen.result.torrent_id
    assert payload["tracks"][0]["confidence"] == round(chosen.score, 2)

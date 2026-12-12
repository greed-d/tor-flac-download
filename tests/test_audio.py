"""Tests for audio inspection and verification."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from conftest import tag_flac, write_flac
from flacdl.errors import AudioError
from flacdl.metadata.audio import probe, verify_file
from flacdl.models import Track

TRACK = Track(
    title="Halo",
    artists=("Beyoncé",),
    album="I Am... Sasha Fierce",
    release_year=2008,
    duration_seconds=261.0,
)


def make_wav(path: Path, *, seconds: float = 1.0, rate: int = 8000, channels: int = 1) -> Path:
    """A minimal valid WAV file (lossless, but not FLAC)."""
    bits = 16
    frames = int(seconds * rate)
    payload = b"\x00" * frames * channels * (bits // 8)
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * channels * bits // 8, 0, bits)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        b"RIFF"
        + struct.pack("<I", 4 + (8 + len(fmt)) + (8 + len(payload)))
        + b"WAVE"
        + b"fmt "
        + struct.pack("<I", len(fmt))
        + fmt
        + b"data"
        + struct.pack("<I", len(payload))
        + payload
    )
    return path


# -- probing -----------------------------------------------------------------------
def test_probe_reads_stream_parameters(tmp_path: Path) -> None:
    path = write_flac(tmp_path / "track.flac", seconds=4.0, sample_rate=48000, bits=24, channels=2)

    info = probe(path)

    assert info.format == "FLAC"
    assert info.is_flac and info.is_lossless
    assert info.duration_seconds == pytest.approx(4.0, abs=0.01)
    assert info.sample_rate == 48000
    assert info.bits_per_sample == 24
    assert info.channels == 2
    assert "FLAC" in info.label and "48 kHz" in info.label and "24-bit" in info.label
    assert not info.tags_present


def test_probe_reads_tags(tmp_path: Path) -> None:
    path = write_flac(tmp_path / "tagged.flac")
    tag_flac(path, title="Halo", artist="Beyoncé", album="I Am... Sasha Fierce", date="2008")

    info = probe(path)

    assert info.title == "Halo"
    assert info.artist == "Beyoncé"
    assert info.album == "I Am... Sasha Fierce"
    assert info.date == "2008"
    assert info.tags_present


def test_probe_rejects_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(AudioError, match="file not found"):
        probe(tmp_path / "nope.flac")


def test_probe_rejects_non_audio(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("not audio", encoding="utf-8")

    with pytest.raises(AudioError, match="not a recognised audio file"):
        probe(path)


def test_probe_rejects_a_corrupt_flac(tmp_path: Path) -> None:
    path = tmp_path / "broken.flac"
    path.write_bytes(b"fLaC" + b"\x01\x02\x03")

    with pytest.raises(AudioError, match="cannot read"):
        probe(path)


# -- verification ------------------------------------------------------------------
def test_valid_flac_verifies(tmp_path: Path) -> None:
    path = write_flac(tmp_path / "track.flac", seconds=261.0)

    result = verify_file(path, track=TRACK)

    assert result.ok
    assert result.issues == ()
    assert result.warnings == ()
    assert result.info is not None and result.info.is_flac
    assert "FLAC" in result.summary


def test_non_flac_is_an_issue(tmp_path: Path) -> None:
    path = make_wav(tmp_path / "track.wav")

    result = verify_file(path, track=TRACK)

    assert not result.ok
    assert any("not a FLAC file" in issue for issue in result.issues)
    assert "WAVE" in result.summary


def test_non_flac_is_accepted_when_not_required(tmp_path: Path) -> None:
    path = make_wav(tmp_path / "track.wav", seconds=2.0)

    result = verify_file(path, track=TRACK, require_flac=False)

    assert result.ok
    assert result.info is not None and not result.info.is_flac


def test_unreadable_file_is_an_issue(tmp_path: Path) -> None:
    path = tmp_path / "truncated.flac"
    path.write_bytes(b"fLaC\x80")

    result = verify_file(path, track=TRACK)

    assert not result.ok
    assert result.summary


def test_duration_mismatch_is_flagged(tmp_path: Path) -> None:
    path = write_flac(tmp_path / "track.flac", seconds=200.0)

    result = verify_file(path, track=TRACK, tolerance=5.0)

    assert result.ok  # usable, but suspicious
    assert any("duration differs by 61.0s" in warning for warning in result.warnings)
    assert "flagged" in result.summary


def test_duration_within_tolerance_is_not_flagged(tmp_path: Path) -> None:
    path = write_flac(tmp_path / "track.flac", seconds=259.0)

    assert verify_file(path, track=TRACK, tolerance=5.0).warnings == ()


def test_mismatched_tags_are_flagged(tmp_path: Path) -> None:
    path = write_flac(tmp_path / "track.flac", seconds=261.0)
    tag_flac(path, title="Completely Different Song", artist="Someone Else")

    result = verify_file(path, track=TRACK)

    assert result.ok
    assert any("tags do not match" in warning for warning in result.warnings)


def test_matching_tags_are_not_flagged(tmp_path: Path) -> None:
    path = write_flac(tmp_path / "track.flac", seconds=261.0)
    tag_flac(path, title="Halo", artist="Beyonce")

    assert verify_file(path, track=TRACK).warnings == ()


def test_verification_without_a_track_only_checks_the_codec(tmp_path: Path) -> None:
    path = write_flac(tmp_path / "track.flac", seconds=1.0)

    result = verify_file(path)

    assert result.ok
    assert result.warnings == ()

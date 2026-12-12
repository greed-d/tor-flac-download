"""Tests for duplicate detection in the output directory."""

from __future__ import annotations

from pathlib import Path

from conftest import tag_flac, write_flac
from flacdl.metadata.duplicates import OutputIndex
from flacdl.models import Track

TRACK = Track(
    title="Halo",
    artists=("Beyoncé",),
    album="I Am... Sasha Fierce",
    release_year=2008,
    duration_seconds=261.0,
)


def test_finds_a_tagged_file(tmp_path: Path) -> None:
    existing = tag_flac(
        write_flac(tmp_path / "Beyoncé/Halo.flac", seconds=261.0),
        title="Halo",
        artist="Beyoncé",
    )

    assert OutputIndex(tmp_path).find(TRACK) == existing


def test_finds_a_file_by_name_when_untagged(tmp_path: Path) -> None:
    existing = write_flac(tmp_path / "Beyoncé - Halo.flac", seconds=300.0)

    assert OutputIndex(tmp_path).find(TRACK, tolerance=60.0) == existing


def test_ignores_a_different_song(tmp_path: Path) -> None:
    tag_flac(write_flac(tmp_path / "Happy.flac"), title="Happy", artist="Pharrell Williams")

    assert OutputIndex(tmp_path).find(TRACK) is None


def test_ignores_a_different_edit_of_the_same_song(tmp_path: Path) -> None:
    # Same artist/title but 30 s longer: a remix or extended version, not our track.
    tag_flac(
        write_flac(tmp_path / "Halo (Extended).flac", seconds=291.0),
        title="Halo",
        artist="Beyoncé",
    )

    index = OutputIndex(tmp_path)

    assert index.find(TRACK, tolerance=5.0) is None
    assert index.find(TRACK, tolerance=60.0) is not None


def test_matches_when_no_duration_is_known(tmp_path: Path) -> None:
    tag_flac(write_flac(tmp_path / "Halo.flac"), title="Halo", artist="Beyoncé")
    untimed = Track(title="Halo", artists=("Beyoncé",))

    assert OutputIndex(tmp_path).find(untimed) is not None


def test_scans_nested_directories(tmp_path: Path) -> None:
    deep = tag_flac(
        write_flac(tmp_path / "Beyoncé/I Am.../03 - Halo.flac", seconds=261.0),
        title="Halo",
        artist="Beyoncé",
    )

    assert OutputIndex(tmp_path, patterns=("*.flac",)).find(TRACK) == deep


def test_unreadable_files_are_skipped(tmp_path: Path) -> None:
    (tmp_path / "broken.flac").write_bytes(b"not audio")
    index = OutputIndex(tmp_path)

    assert index.find(TRACK) is None
    assert index.indexed == 0


def test_only_scanned_extensions_are_indexed(tmp_path: Path) -> None:
    tag_flac(write_flac(tmp_path / "Halo.flac", seconds=261.0), title="Halo", artist="Beyoncé")
    (tmp_path / "notes.txt").write_text("not audio", encoding="utf-8")

    assert OutputIndex(tmp_path, patterns=("*.flac",)).indexed == 1


def test_missing_directory_is_harmless(tmp_path: Path) -> None:
    index = OutputIndex(tmp_path / "does-not-exist")

    assert index.find(TRACK) is None
    assert index.indexed == 0


def test_entry_limit_is_respected(tmp_path: Path) -> None:
    for index in range(5):
        tag_flac(
            write_flac(tmp_path / f"Halo {index}.flac", seconds=261.0),
            title="Halo",
            artist="Beyoncé",
        )

    output_index = OutputIndex(tmp_path, max_entries=2)

    assert output_index.indexed <= 2


def test_index_is_built_once(tmp_path: Path) -> None:
    write_flac(tmp_path / "Halo.flac", seconds=261.0)
    index = OutputIndex(tmp_path)

    index.find(TRACK)
    first = index.indexed
    write_flac(tmp_path / "Added Later.flac", seconds=10.0)

    assert index.indexed == first  # the scan is not repeated mid-run

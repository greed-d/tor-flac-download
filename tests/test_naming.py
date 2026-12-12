"""Tests for the naming template renderer and output-path safety."""

from __future__ import annotations

from pathlib import Path

from flacdl.models import Track
from flacdl.naming import prune_empty_dirs, render_output_path, unique_path

TRACK = Track(
    title="Halo",
    artists=("Beyoncé",),
    album="I Am... Sasha Fierce",
    release_year=2008,
    track_number=3,
)


DEFAULT_TEMPLATE = "{artist}/{album}/{track_number} - {title}"


def render(
    track: Track = TRACK,
    *,
    source: str = "Album/03 - Halo.flac",
    template: str = DEFAULT_TEMPLATE,
    sanitize: bool = True,
    max_segment_length: int = 180,
) -> Path:
    return render_output_path(
        track,
        Path(source),
        template=template,
        sanitize=sanitize,
        max_segment_length=max_segment_length,
    )


def test_default_template() -> None:
    assert render() == Path("Beyoncé/I Am... Sasha Fierce/03 - Halo.flac")


def test_missing_album_and_track_number_leave_no_gaps() -> None:
    track = Track(title="Untitled", artists=("Nobody",))

    assert render(track) == Path("Nobody/Untitled.flac")


def test_unknown_artist_is_used_when_missing() -> None:
    assert render(Track(title="Song")) == Path("Unknown Artist/Song.flac")


def test_year_and_extension_placeholders() -> None:
    result = render(template="{artist} - {title} ({year}){ext}")

    assert result == Path("Beyoncé - Halo (2008).flac")


def test_extension_comes_from_the_source_file() -> None:
    assert render(source="track.MP3").suffix == ".mp3"


def test_slashes_in_values_do_not_create_directories() -> None:
    track = Track(title="Back In Black", artists=("AC/DC",), album="Album/Two")

    result = render(track)

    assert result == Path("AC_DC/Album_Two/Back In Black.flac")


def test_illegal_characters_are_replaced() -> None:
    track = Track(title='What? *Really*: "Yes"', artists=("A|B",), album="C<>D")

    result = render(track)

    assert "?" not in str(result)
    assert "*" not in str(result)
    assert ":" not in str(result)
    assert "|" not in str(result)


def test_sanitizing_can_be_disabled() -> None:
    track = Track(title="Song", artists=("AC/DC",))

    result = render(track, sanitize=False)

    assert result == Path("AC/DC/Song.flac")


def test_long_segments_are_truncated() -> None:
    track = Track(title="Song", artists=("A" * 300,))

    result = render(track, max_segment_length=40)

    assert len(result.parts[0]) == 40


def test_unique_path_avoids_overwriting(tmp_path: Path) -> None:
    target = tmp_path / "Song.flac"
    target.write_bytes(b"one")

    first = unique_path(target)
    first.write_bytes(b"two")
    second = unique_path(target)

    assert first == tmp_path / "Song (1).flac"
    assert second == tmp_path / "Song (2).flac"
    assert target.read_bytes() == b"one"


def test_unique_path_returns_the_path_when_free(tmp_path: Path) -> None:
    assert unique_path(tmp_path / "free.flac") == tmp_path / "free.flac"


def test_prune_empty_dirs_stops_at_the_root(tmp_path: Path) -> None:
    root = tmp_path / "downloads"
    nested = root / "Album" / "CD1"
    nested.mkdir(parents=True)
    (nested / "track.flac").write_bytes(b"x")

    prune_empty_dirs(nested, stop=root)  # not empty: nothing happens
    assert nested.is_dir()

    (nested / "track.flac").unlink()
    prune_empty_dirs(nested, stop=root)

    assert not nested.exists()
    assert not (root / "Album").exists()
    assert root.exists()


def test_prune_empty_dirs_leaves_other_files_alone(tmp_path: Path) -> None:
    root = tmp_path / "downloads"
    album = root / "Album"
    album.mkdir(parents=True)
    (album / "other.flac").write_bytes(b"x")

    prune_empty_dirs(album, stop=root)

    assert album.is_dir()

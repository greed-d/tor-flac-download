"""Tests for the Exportify CSV importer."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import EXPORTIFY_HEADER, CsvWriter, render_csv
from flacdl.errors import PlaylistImportError
from flacdl.importers import get_source
from flacdl.importers.exportify import (
    DurationUnit,
    load_playlist,
    parse_duration,
    parse_release_year,
    parse_spotify_id,
)


def test_loads_exportify_export(exportify_csv: Path) -> None:
    result = load_playlist(exportify_csv)

    assert len(result) == 3
    assert result.source == exportify_csv
    assert result.duplicate_count == 0
    assert result.skipped == ()
    assert "Track Name" in result.columns

    rick = result.tracks[0]
    assert rick.title == "Never Gonna Give You Up"
    assert rick.artists == ("Rick Astley",)
    assert rick.album == "Whenever You Need Somebody"
    assert rick.release_year == 1987
    assert rick.duration_seconds == 213.572
    assert rick.spotify_id == "4uLU6hMCjMI75M1A2tKUQC"
    assert rick.playlist_index == 0
    assert rick.source_row == 2


def test_preserves_csv_order(exportify_csv: Path) -> None:
    result = load_playlist(exportify_csv)

    assert [track.title for track in result] == [
        "Never Gonna Give You Up",
        "Happy",
        "Blinding Lights",
    ]
    assert [track.playlist_index for track in result.tracks] == [0, 1, 2]


def test_drops_duplicates_but_keeps_first_occurrence(write_csv: CsvWriter) -> None:
    rows = [
        {"Track Name": "Song", "Artist Name(s)": "A", "Duration (ms)": "1000"},
        {"Track Name": "Other", "Artist Name(s)": "B", "Duration (ms)": "2000"},
        {
            "Track Name": "Song",
            "Artist Name(s)": "A",
            "Duration (ms)": "1000",
            "Spotify Track ID": "dup",
        },
    ]
    # First "Song" has no id, so it is identified by metadata; the third row has an
    # id and is therefore a *different* key, proving ids take precedence.
    path = write_csv(render_csv(rows))

    result = load_playlist(path)
    assert len(result) == 3
    assert result.duplicate_count == 0

    same = [
        {"Track Name": "Song", "Artist Name(s)": "A", "Spotify Track ID": "same"},
        {"Track Name": "Song", "Artist Name(s)": "A", "Spotify Track ID": "same"},
        {"Track Name": "Song", "Artist Name(s)": "A", "Spotify Track ID": "same"},
    ]
    result = load_playlist(write_csv(render_csv(same), name="dupes.csv"))
    assert len(result) == 1
    assert result.duplicate_count == 2
    assert result.tracks[0].playlist_index == 0


def test_can_disable_deduplication(write_csv: CsvWriter) -> None:
    rows = [
        {"Track Name": "Song", "Spotify Track ID": "same"},
        {"Track Name": "Song", "Spotify Track ID": "same"},
    ]
    result = load_playlist(write_csv(render_csv(rows)), deduplicate=False)

    assert len(result) == 2
    assert result.duplicate_count == 0


def test_handles_missing_and_malformed_metadata(write_csv: CsvWriter) -> None:
    rows = [
        {
            "Track Name": "Sparse",
            "Artist Name(s)": "",
            "Album Name": "",
            "Release Date": "",
            "Duration (ms)": "",
        },
        {"Track Name": "Bad Duration", "Duration (ms)": "not-a-number"},
        {"Track Name": "Year Without Digits", "Release Date": "unknown"},
    ]
    result = load_playlist(write_csv(render_csv(rows)))

    sparse = result.tracks[0]
    assert sparse.artists == ()
    assert sparse.album is None
    assert sparse.release_year is None
    assert sparse.duration_seconds is None
    assert result.tracks[1].duration_seconds is None
    assert result.tracks[2].release_year is None


def test_multiple_artists_are_split(write_csv: CsvWriter) -> None:
    rows = [{"Track Name": "Collab", "Artist Name(s)": "A; B | C, D"}]
    result = load_playlist(write_csv(render_csv(rows)))

    assert result.tracks[0].artists == ("A", "B", "C, D")


def test_skips_rows_without_a_track_name(write_csv: CsvWriter) -> None:
    rows = [
        {"Track Name": "Fine"},
        {"Track Name": "   ", "Artist Name(s)": "Someone"},
        {"Track Name": "", "Album Name": "Album"},
    ]
    result = load_playlist(write_csv(render_csv(rows)))

    assert len(result) == 1
    assert [row.row_number for row in result.skipped] == [3, 4]
    assert all("track name" in row.reason for row in result.skipped)
    assert result.skipped[0].raw["Artist Name(s)"] == "Someone"


def test_alternate_header_spelling_and_column_order(write_csv: CsvWriter) -> None:
    header = ["Title", "Artist", "Album", "Year", "Duration (seconds)", "Track No"]
    rows = [("Song", "Artist", "Album", "1999", "225", "7/12")]
    result = load_playlist(write_csv(render_csv(rows, header=header)))

    track = result.tracks[0]
    assert track.title == "Song"
    assert track.artists == ("Artist",)
    assert track.album == "Album"
    assert track.release_year == 1999
    assert track.duration_seconds == 225.0
    assert track.track_number == 7


def test_handles_utf8_bom(exportify_csv: Path) -> None:
    raw = exportify_csv.read_bytes()
    exportify_csv.write_bytes(b"\xef\xbb\xbf" + raw)

    result = load_playlist(exportify_csv)

    assert len(result) == 3
    assert result.tracks[0].title == "Never Gonna Give You Up"


def test_falls_back_to_cp1252(tmp_path: Path) -> None:
    text = render_csv([{"Track Name": "Café", "Artist Name(s)": "Édith Piaf"}])
    path = tmp_path / "cp1252.csv"
    path.write_bytes(text.encode("cp1252"))

    result = load_playlist(path)

    assert result.tracks[0].title == "Café"
    assert result.tracks[0].artists == ("Édith Piaf",)


def test_ignores_blank_lines(exportify_csv: Path) -> None:
    text = exportify_csv.read_text(encoding="utf-8").rstrip("\r\n") + "\n\n,\n"
    exportify_csv.write_text(text, encoding="utf-8")

    result = load_playlist(exportify_csv)

    assert len(result) == 3


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(PlaylistImportError, match="not found"):
        load_playlist(tmp_path / "nope.csv")


def test_directory_raises(tmp_path: Path) -> None:
    with pytest.raises(PlaylistImportError, match="directory"):
        load_playlist(tmp_path)


def test_empty_file_raises(tmp_path: Path) -> None:
    path = tmp_path / "empty.csv"
    path.write_text("", encoding="utf-8")

    with pytest.raises(PlaylistImportError, match="empty"):
        load_playlist(path)


def test_header_only_file_raises(write_csv: CsvWriter) -> None:
    path = write_csv(",".join(EXPORTIFY_HEADER) + "\n")

    with pytest.raises(PlaylistImportError, match="no data rows"):
        load_playlist(path)


def test_unrecognised_columns_raise_with_headers(write_csv: CsvWriter) -> None:
    path = write_csv("foo,bar\n1,2\n")

    with pytest.raises(PlaylistImportError) as excinfo:
        load_playlist(path)

    message = str(excinfo.value)
    assert "track-name column" in message
    assert "foo" in message and "bar" in message


def test_summary_reports_problems(write_csv: CsvWriter) -> None:
    rows = [
        {"Track Name": "Song", "Spotify Track ID": "same"},
        {"Track Name": "Song", "Spotify Track ID": "same"},
        {"Track Name": "", "Artist Name(s)": "Nobody"},
    ]
    result = load_playlist(write_csv(render_csv(rows)))

    assert "1 track" in result.summary
    assert "1 duplicate" in result.summary
    assert "1 unusable" in result.summary


@pytest.mark.parametrize(
    ("raw", "unit", "expected"),
    [
        ("213572", "ms", 213.572),
        ("225", "seconds", 225.0),
        ("210000", "auto", 210.0),
        ("210", "auto", 210.0),
        ("3:45", "auto", 225.0),
        ("1:02:03", "auto", 3723.0),
        ("3,5", "seconds", 3.5),
        ("", "ms", None),
        ("abc", "ms", None),
        ("-5", "seconds", None),
        ("1:2:3:4", "auto", None),
        ("a:b", "auto", None),
    ],
)
def test_parse_duration(raw: str, unit: DurationUnit, expected: float | None) -> None:
    assert parse_duration(raw, unit) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1987-11-12", 1987),
        ("2019", 2019),
        ("17/05/2019", 2019),
        ("", None),
        ("unknown", None),
        ("4321", None),
    ],
)
def test_parse_release_year(raw: str, expected: int | None) -> None:
    assert parse_release_year(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("spotify:track:abc123", "abc123"),
        ("abc123", "abc123"),
        ("", None),
    ],
)
def test_parse_spotify_id(raw: str, expected: str | None) -> None:
    assert parse_spotify_id(raw) == expected


def test_get_source_factory(exportify_csv: Path) -> None:
    result = get_source("exportify").load(exportify_csv)

    assert len(result) == 3

    with pytest.raises(ValueError, match="unknown playlist source"):
        get_source("nope")


def test_explicit_encoding_is_used(tmp_path: Path) -> None:
    text = render_csv([{"Track Name": "Café", "Artist Name(s)": "Édith Piaf"}])
    path = tmp_path / "latin.csv"
    path.write_bytes(text.encode("cp1252"))

    assert load_playlist(path, encoding="cp1252").tracks[0].title == "Café"


def test_wrong_explicit_encoding_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "utf8.csv"
    path.write_text(render_csv([{"Track Name": "Café"}]), encoding="utf-8")

    with pytest.raises(PlaylistImportError, match="cannot decode"):
        load_playlist(path, encoding="ascii")


def test_parse_int_reads_leading_number() -> None:
    from flacdl.importers.exportify import parse_int

    assert parse_int("7/12") == 7
    assert parse_int(" 03 ") == 3
    assert parse_int("") is None
    assert parse_int("abc") is None


def test_parse_spotify_id_from_local_uri() -> None:
    from flacdl.importers.exportify import parse_spotify_id

    assert parse_spotify_id("spotify:local:artist:album:title:120") == "120"
    assert parse_spotify_id("spotify:track:ABC123") == "ABC123"


def test_crlf_line_endings_and_extra_columns(write_csv: CsvWriter) -> None:
    header = ["Track Name", "Artist Name(s)", ""]
    text = "Track Name,Artist Name(s),\r\nSong,Artist,,\r\n"
    path = write_csv(text, name="crlf.csv")

    result = load_playlist(path)

    assert len(result) == 1
    assert result.tracks[0].title == "Song"
    assert header  # kept for readability of the fixture above

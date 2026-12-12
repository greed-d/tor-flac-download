"""Tests for the CLI surface that exists so far."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

import flacdl.main
from conftest import (
    FakeBackend,
    FakeSearchProvider,
    make_flac_bytes,
    make_status,
    render_csv,
    tag_flac,
    write_flac,
)
from flacdl import __version__
from flacdl.cli import app
from flacdl.config import AppConfig, read_config_file
from flacdl.errors import ConfigError, DownloadError, SearchError, SearchUnavailableError
from flacdl.models import TorrentResult, Track
from flacdl.search import SearchEngine
from flacdl.torrent.base import TorrentFile, TorrentState

runner = CliRunner()

SINGLE = TorrentResult(
    name="Beyonce - Halo [FLAC] [Single]", torrent_id="single", seeders=20, size="80 MB"
)
SECOND_BEST = TorrentResult(
    name="Beyonce - I Am... Sasha Fierce (2008) [FLAC]", torrent_id="album", seeders=50
)
SINGLE_TRACK = Track(
    title="Halo",
    artists=("Beyoncé",),
    album="I Am... Sasha Fierce",
    release_year=2008,
    duration_seconds=261.0,
)


@pytest.fixture
def isolated_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep the log file (and therefore $HOME) out of the real filesystem."""
    log_file = tmp_path / "logs" / "flacdl.log"
    monkeypatch.setenv("FLACDL__GENERAL__LOG_FILE", str(log_file))
    return log_file


def test_version_flag() -> None:
    result = runner.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.stdout.strip() == f"flacdl {__version__}"


def test_help_lists_config_group() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "config" in result.stdout


def test_config_init_writes_default_file(tmp_path: Path, isolated_log: Path) -> None:
    target = tmp_path / "cfg" / "config.toml"

    result = runner.invoke(app, ["config", "init", "--path", str(target)])

    assert result.exit_code == 0, result.stdout
    assert str(target) in result.stdout
    assert target.is_file()
    assert read_config_file(target).search.min_seeders == 2


def test_config_init_refuses_to_overwrite(tmp_path: Path, isolated_log: Path) -> None:
    target = tmp_path / "config.toml"
    target.write_text("[search]\nmin_seeders = 1\n", encoding="utf-8")

    result = runner.invoke(app, ["config", "init", "--path", str(target)])

    # main() renders ConfigError as a message; the command itself raises it.
    assert isinstance(result.exception, ConfigError)
    assert "already exists" in str(result.exception)


def test_config_init_force_overwrites(tmp_path: Path, isolated_log: Path) -> None:
    target = tmp_path / "config.toml"
    target.write_text("[search]\nmin_seeders = 1\n", encoding="utf-8")

    result = runner.invoke(app, ["config", "init", "--path", str(target), "--force"])

    assert result.exit_code == 0
    assert read_config_file(target).search.min_seeders == 2


def test_config_path_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "explicit.toml"

    result = runner.invoke(app, ["--config", str(target), "config", "path"])

    assert result.exit_code == 0
    assert result.stdout.strip() == str(target)


def test_config_show_prints_toml_and_creates_config(tmp_path: Path, isolated_log: Path) -> None:
    target = tmp_path / "config.toml"

    result = runner.invoke(app, ["--config", str(target), "config", "show"])

    assert result.exit_code == 0, result.stdout
    assert target.is_file()  # first launch generates the default config
    assert "[search]" in result.stdout
    assert "[downloads.naming]" in result.stdout
    assert "min_match_score = 75" in result.stdout


def test_config_show_masks_password(tmp_path: Path, isolated_log: Path) -> None:
    target = tmp_path / "config.toml"
    target.write_text('[downloads]\npassword = "hunter2"\n', encoding="utf-8")

    masked = runner.invoke(app, ["--config", str(target), "config", "show"])
    assert masked.exit_code == 0
    assert "hunter2" not in masked.stdout
    assert "**********" in masked.stdout

    revealed = runner.invoke(app, ["--config", str(target), "config", "show", "--reveal-secrets"])
    assert revealed.exit_code == 0
    assert "hunter2" in revealed.stdout


def test_config_show_reports_invalid_config(tmp_path: Path, isolated_log: Path) -> None:
    target = tmp_path / "config.toml"
    target.write_text("[search]\nmin_seeders = -1\n", encoding="utf-8")

    result = runner.invoke(app, ["--config", str(target), "config", "show"])

    assert isinstance(result.exception, ConfigError)
    assert "min_seeders" in str(result.exception)


def test_main_renders_expected_errors_as_messages(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom() -> None:
        raise ConfigError("something is wrong")

    monkeypatch.setattr(flacdl.main, "app", boom)

    assert flacdl.main.main() == 1
    captured = capsys.readouterr()
    assert "something is wrong" in captured.err


def test_main_reports_interrupts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(flacdl.main, "app", boom)

    assert flacdl.main.main() == 130
    assert "interrupted" in capsys.readouterr().err


def test_main_returns_zero_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flacdl.main, "app", lambda: None)

    assert flacdl.main.main() == 0


# --------------------------------------------------------------------------------------
# `flacdl search` (Milestone 2)
# --------------------------------------------------------------------------------------
@pytest.fixture
def search_csv(tmp_path: Path) -> Path:
    path = tmp_path / "playlist.csv"
    path.write_text(
        render_csv(
            [
                {
                    "Track Name": "Halo",
                    "Artist Name(s)": "Beyoncé",
                    "Album Name": "I Am... Sasha Fierce",
                    "Release Date": "2008-11-18",
                    "Duration (ms)": "261000",
                }
            ]
        ),
        encoding="utf-8",
    )
    return path


def _use_provider(monkeypatch: pytest.MonkeyPatch, provider: FakeSearchProvider) -> None:
    def build(config: AppConfig) -> SearchEngine:
        return SearchEngine(provider, search=config.search, matching=config.matching)

    monkeypatch.setattr("flacdl.cli._build_search_engine", build)


def test_search_json_reports_the_selected_torrent(
    tmp_path: Path, isolated_log: Path, search_csv: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeSearchProvider({"Beyoncé Halo": [SINGLE]})
    _use_provider(monkeypatch, provider)
    config = tmp_path / "config.toml"

    result = runner.invoke(
        app, ["--config", str(config), "search", "--csv", str(search_csv), "--json"]
    )

    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert len(payload) == 1
    decision = payload[0]
    assert decision["status"] == "matched"
    assert decision["confidence"] >= 75
    assert decision["selected"]["name"] == SINGLE.name
    assert decision["selected"]["format"] == "flac"
    assert decision["track"]["title"] == "Halo"
    assert decision["queries"] == ["Beyoncé Halo"]


def test_search_human_output_shows_progress_and_summary(
    tmp_path: Path, isolated_log: Path, search_csv: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [SINGLE]}))

    result = runner.invoke(
        app, ["--config", str(tmp_path / "config.toml"), "search", "--csv", str(search_csv)]
    )

    assert result.exit_code == 0, result.stdout
    assert "Halo" in result.stdout
    assert SINGLE.name in result.stdout
    assert "1 matched" in result.stdout
    assert "0 unavailable" in result.stdout
    assert "0 failed" in result.stdout


def test_search_reports_unavailable_tracks(
    tmp_path: Path, isolated_log: Path, search_csv: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_provider(monkeypatch, FakeSearchProvider())

    result = runner.invoke(
        app,
        ["--config", str(tmp_path / "config.toml"), "search", "--csv", str(search_csv), "--json"],
    )

    assert result.exit_code == 0
    decision = json.loads(result.stdout)[0]
    assert decision["status"] == "unavailable"
    assert decision["selected"] is None
    assert "no search results" in decision["reason"]


def test_search_applies_cli_overrides(
    tmp_path: Path, isolated_log: Path, search_csv: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, object] = {}
    provider = FakeSearchProvider({"Beyoncé Halo": [SINGLE]})

    def build(config: AppConfig) -> SearchEngine:
        seen["max_results"] = config.search.max_results
        seen["min_match_score"] = config.search.min_match_score
        seen["csv"] = str(config.general.csv_path)
        return SearchEngine(provider, search=config.search, matching=config.matching)

    monkeypatch.setattr("flacdl.cli._build_search_engine", build)

    result = runner.invoke(
        app,
        [
            "--config",
            str(tmp_path / "config.toml"),
            "search",
            "--csv",
            str(search_csv),
            "--limit",
            "3",
            "--min-score",
            "99",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.stdout
    assert seen["max_results"] == 3
    assert seen["min_match_score"] == 99
    assert seen["csv"] == str(search_csv)


def test_search_reports_per_track_provider_failures(
    tmp_path: Path, isolated_log: Path, search_csv: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single-track error is reported, not fatal."""
    _use_provider(monkeypatch, FakeSearchProvider(fail_with=SearchError("1337x is down")))

    result = runner.invoke(
        app,
        ["--config", str(tmp_path / "config.toml"), "search", "--csv", str(search_csv), "--json"],
    )

    assert result.exit_code == 0
    decision = json.loads(result.stdout)[0]
    assert decision["status"] == "failed"
    assert "search failed" in decision["reason"]


def test_search_aborts_when_the_provider_is_unavailable(
    tmp_path: Path, isolated_log: Path, search_csv: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_provider(
        monkeypatch,
        FakeSearchProvider(fail_with=SearchUnavailableError("1337x is blocking requests")),
    )

    result = runner.invoke(
        app,
        [
            "--config",
            str(tmp_path / "config.toml"),
            "search",
            "--csv",
            str(search_csv),
        ],
    )

    assert result.exit_code == 1
    assert "search aborted" in result.stderr
    assert "1337x is blocking requests" in result.stderr


def test_search_abort_still_emits_json_for_completed_tracks(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    playlist = tmp_path / "playlist.csv"
    playlist.write_text(
        render_csv(
            [
                {
                    "Track Name": "Halo",
                    "Artist Name(s)": "Beyoncé",
                    "Album Name": "I Am... Sasha Fierce",
                },
                {"Track Name": "Happy", "Artist Name(s)": "Pharrell Williams"},
            ]
        ),
        encoding="utf-8",
    )

    class AbortingProvider(FakeSearchProvider):
        def search(self, query: str, *, limit: int) -> Sequence[TorrentResult]:
            if "Happy" in query:
                raise SearchUnavailableError("1337x went away")
            return [SINGLE]

    _use_provider(monkeypatch, AbortingProvider())

    result = runner.invoke(
        app,
        ["--config", str(tmp_path / "config.toml"), "search", "--csv", str(playlist), "--json"],
    )

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert [item["status"] for item in payload] == ["matched"]
    assert "search aborted" in result.stderr


# --------------------------------------------------------------------------------------
# `flacdl backend check` (Milestone 3)
# --------------------------------------------------------------------------------------
def test_backend_check_reports_the_qbittorrent_version(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend(version="5.0.4")
    monkeypatch.setattr("flacdl.cli._build_backend", lambda config: backend)

    result = runner.invoke(app, ["--config", str(tmp_path / "config.toml"), "backend", "check"])

    assert result.exit_code == 0, result.stdout
    assert "qbittorrent" in result.stdout
    assert "5.0.4" in result.stdout


def test_backend_check_reports_connection_errors(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class UnreachableBackend(FakeBackend):
        def health_check(self) -> str:
            raise DownloadError("cannot reach qBittorrent at http://localhost:8080")

    monkeypatch.setattr("flacdl.cli._build_backend", lambda config: UnreachableBackend())

    result = runner.invoke(app, ["--config", str(tmp_path / "config.toml"), "backend", "check"])

    assert isinstance(result.exception, DownloadError)
    assert "cannot reach qBittorrent" in str(result.exception)


def test_backend_check_rejects_unimplemented_backends(tmp_path: Path, isolated_log: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text('[downloads]\nbackend = "libtorrent"\n', encoding="utf-8")

    result = runner.invoke(app, ["--config", str(config), "backend", "check"])

    assert isinstance(result.exception, ConfigError)
    assert "not implemented yet" in str(result.exception)


# --------------------------------------------------------------------------------------
# `flacdl run` (Milestone 4)
# --------------------------------------------------------------------------------------
HALO_TRACK_CSV = [
    {
        "Track Name": "Halo",
        "Artist Name(s)": "Beyoncé",
        "Album Name": "I Am... Sasha Fierce",
        "Release Date": "2008-11-18",
        "Duration (ms)": "261000",
        "Track Number": "3",
    }
]


PLAYLIST_HEADER = [
    "Track Name",
    "Artist Name(s)",
    "Album Name",
    "Release Date",
    "Duration (ms)",
    "Track Number",
]


def write_run_config(tmp_path: Path, rows: list[dict[str, str]] | None = None) -> Path:
    """Config + playlist pointing entirely at ``tmp_path``."""
    playlist = tmp_path / "playlist.csv"
    playlist.write_text(
        render_csv(rows or HALO_TRACK_CSV, header=PLAYLIST_HEADER), encoding="utf-8"
    )
    config = tmp_path / "config.toml"
    config.write_text(
        "\n".join(
            [
                "[general]",
                f'csv_path = "{playlist}"',
                f'download_dir = "{tmp_path / "out"}"',
                f'temp_dir = "{tmp_path / "scratch"}"',
                "[downloads]",
                "min_free_space_gb = 0.0",
                "poll_interval_seconds = 0.05",
                "[database]",
                f'path = "{tmp_path / "library.db"}"',
            ]
        ),
        encoding="utf-8",
    )
    return config


def test_run_dry_run_matches_but_downloads_nothing(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLUMNS", "200")  # keep the results table from truncating names
    config = write_run_config(tmp_path)
    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [SINGLE]}))

    result = runner.invoke(app, ["--config", str(config), "run", "--dry-run"])

    assert result.exit_code == 0, result.stdout
    assert "matched" in result.stdout
    assert SINGLE.name in result.stdout
    assert "1 matched" in result.stdout
    assert "dry run" in result.stdout
    assert not (tmp_path / "out").exists()


def test_run_downloads_and_files_the_track(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    scratch = tmp_path / "scratch" / "downloads"
    # A real (synthetic) FLAC whose duration matches the playlist CSV.
    write_flac(scratch / "Album/03 - Halo.flac", seconds=261.0)

    backend = FakeBackend(
        [TorrentFile(index=2, name="Album/03 - Halo.flac", size=12)],
        [make_status(state=TorrentState.COMPLETED, progress=1.0, save_path=scratch)],
        version="5.0.4",
    )
    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [SINGLE]}))
    monkeypatch.setattr("flacdl.cli._build_backend", lambda config: backend)

    result = runner.invoke(app, ["--config", str(config), "run"])

    assert result.exit_code == 0, result.stdout
    filed = tmp_path / "out" / "Beyoncé" / "I Am... Sasha Fierce" / "03 - Halo.flac"
    assert filed.read_bytes() == make_flac_bytes(seconds=261.0)
    assert "completed" in result.stdout
    assert "1 downloaded" in result.stdout
    # Added paused, told qBittorrent to fetch only the track.
    assert backend.added[0][2] is True
    assert backend.selected == [([2], True)]


def test_run_reports_unavailable_tracks(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    _use_provider(monkeypatch, FakeSearchProvider())

    result = runner.invoke(app, ["--config", str(config), "run", "--dry-run"])

    assert result.exit_code == 0
    assert "unavailable" in result.stdout
    assert "no search results" in result.stdout


def test_run_stops_when_the_backend_is_unreachable(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [SINGLE]}))

    class UnreachableBackend(FakeBackend):
        def health_check(self) -> str:
            raise DownloadError("cannot reach qBittorrent at http://localhost:8080")

    monkeypatch.setattr("flacdl.cli._build_backend", lambda config: UnreachableBackend())

    result = runner.invoke(app, ["--config", str(config), "run"])

    assert result.exit_code == 1
    assert "download backend unavailable" in result.stderr


def test_run_exits_nonzero_when_a_download_fails(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    backend = FakeBackend(
        [TorrentFile(index=0, name="Album/01 - Something Else.flac", size=9)],
        [make_status(state=TorrentState.COMPLETED, progress=1.0, save_path=tmp_path / "scratch")],
    )
    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [SINGLE]}))
    monkeypatch.setattr("flacdl.cli._build_backend", lambda config: backend)

    result = runner.invoke(app, ["--config", str(config), "run"])

    assert result.exit_code == 1
    assert "failed" in result.stdout
    assert "0 downloaded" in result.stdout


def test_run_aborts_when_search_is_unavailable(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    _use_provider(
        monkeypatch,
        FakeSearchProvider(fail_with=SearchUnavailableError("1337x is blocking requests")),
    )

    result = runner.invoke(app, ["--config", str(config), "run", "--dry-run"])

    assert result.exit_code == 1
    assert "search aborted" in result.stderr


# --------------------------------------------------------------------------------------
# Provider selection (fallback support)
# --------------------------------------------------------------------------------------
def test_search_engine_uses_the_configured_providers(tmp_path: Path, isolated_log: Path) -> None:
    from flacdl.cli import _build_search_engine
    from flacdl.config import AppConfig, SearchProvider

    default = _build_search_engine(AppConfig())
    assert default.provider.name == "fallback"  # 1337x + thepiratebay

    only_1337x = AppConfig()
    only_1337x.search.fallback_providers = ()
    assert _build_search_engine(only_1337x).provider.name == "1337x"

    pirate_bay = AppConfig()
    pirate_bay.search.provider = SearchProvider.THEPIRATEBAY
    pirate_bay.search.fallback_providers = ()
    assert _build_search_engine(pirate_bay).provider.name == "thepiratebay"


# --------------------------------------------------------------------------------------
# Persistence, status and retry (Milestone 5)
# --------------------------------------------------------------------------------------
def downloadable_backend(tmp_path: Path) -> FakeBackend:
    """A backend whose torrent contains the track, with the file already fetched."""
    scratch = tmp_path / "scratch" / "downloads"
    # 261 s matches the playlist CSV, so verification does not flag the duration.
    write_flac(scratch / "Album/03 - Halo.flac", seconds=261.0)
    return FakeBackend(
        [TorrentFile(index=2, name="Album/03 - Halo.flac", size=12)],
        [make_status(state=TorrentState.COMPLETED, progress=1.0, save_path=scratch)],
    )


def test_run_records_tracks_and_skips_them_next_time(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    backend = downloadable_backend(tmp_path)
    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [SINGLE]}))
    monkeypatch.setattr("flacdl.cli._build_backend", lambda config: backend)

    first = runner.invoke(app, ["--config", str(config), "run"])
    assert first.exit_code == 0, first.stdout
    filed = tmp_path / "out" / "Beyoncé" / "I Am... Sasha Fierce" / "03 - Halo.flac"
    assert filed.is_file()

    second = runner.invoke(app, ["--config", str(config), "run"])

    assert second.exit_code == 0, second.stdout
    assert "already in library" in second.stdout
    assert len(backend.added) == 1  # nothing was downloaded twice


def test_run_force_ignores_the_library(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    backend = downloadable_backend(tmp_path)
    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [SINGLE]}))
    monkeypatch.setattr("flacdl.cli._build_backend", lambda config: backend)

    runner.invoke(app, ["--config", str(config), "run"])
    downloadable_backend(tmp_path)  # the previous run moved the file away
    forced = runner.invoke(app, ["--config", str(config), "run", "--force"])

    assert forced.exit_code == 0, forced.stdout
    assert len(backend.added) == 2


def test_status_reports_the_library(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    backend = downloadable_backend(tmp_path)
    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [SINGLE]}))
    monkeypatch.setattr("flacdl.cli._build_backend", lambda config: backend)
    runner.invoke(app, ["--config", str(config), "run"])

    result = runner.invoke(app, ["--config", str(config), "status"])

    assert result.exit_code == 0, result.stdout
    assert "Halo" in result.stdout
    assert "completed" in result.stdout
    assert "1 downloaded" in result.stdout


def test_status_json(tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = write_run_config(tmp_path)
    backend = downloadable_backend(tmp_path)
    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [SINGLE]}))
    monkeypatch.setattr("flacdl.cli._build_backend", lambda config: backend)
    runner.invoke(app, ["--config", str(config), "run"])

    result = runner.invoke(app, ["--config", str(config), "status", "--json"])

    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["counts"]["completed"] == 1
    assert payload["tracks"][0]["title"] == "Halo"
    assert payload["tracks"][0]["attempts"] == 1


def test_status_on_an_empty_library(tmp_path: Path, isolated_log: Path) -> None:
    config = write_run_config(tmp_path)

    result = runner.invoke(app, ["--config", str(config), "status"])

    assert result.exit_code == 0
    assert "no tracks recorded yet" in result.stdout


def test_retry_downloads_previously_unavailable_tracks(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    backend = downloadable_backend(tmp_path)
    monkeypatch.setattr("flacdl.cli._build_backend", lambda config: backend)

    _use_provider(monkeypatch, FakeSearchProvider())  # nothing found the first time
    first = runner.invoke(app, ["--config", str(config), "run"])
    assert first.exit_code == 0
    assert "unavailable" in first.stdout

    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [SINGLE]}))
    retry = runner.invoke(app, ["--config", str(config), "retry"])

    assert retry.exit_code == 0, retry.stdout
    assert "1 downloaded" in retry.stdout
    assert list((tmp_path / "out").rglob("Halo.flac"))

    status = runner.invoke(app, ["--config", str(config), "status", "--json"])
    record = json.loads(status.stdout)["tracks"][0]
    assert record["status"] == "completed"
    assert record["attempts"] == 2


def test_retry_with_nothing_to_retry(tmp_path: Path, isolated_log: Path) -> None:
    config = write_run_config(tmp_path)

    result = runner.invoke(app, ["--config", str(config), "retry"])

    assert result.exit_code == 0
    assert "nothing to retry" in result.stdout


def test_retry_status_filter_is_validated(tmp_path: Path, isolated_log: Path) -> None:
    config = write_run_config(tmp_path)

    result = runner.invoke(app, ["--config", str(config), "retry", "--status", "nonsense"])

    assert result.exit_code != 0


# --------------------------------------------------------------------------------------
# `flacdl verify` and duplicate detection (Milestone 6)
# --------------------------------------------------------------------------------------
def test_verify_accepts_good_files(tmp_path: Path, isolated_log: Path) -> None:
    good = write_flac(tmp_path / "music/Artist - Song.flac", seconds=200.0)

    result = runner.invoke(app, ["verify", str(tmp_path / "music")])

    assert result.exit_code == 0, result.stdout
    assert "FLAC" in result.stdout
    assert "ok" in result.stdout
    assert good.is_file()


def test_verify_reports_broken_files(tmp_path: Path, isolated_log: Path) -> None:
    write_flac(tmp_path / "good.flac", seconds=12.0)
    (tmp_path / "broken.flac").write_bytes(b"fLaC\x00\x01")

    result = runner.invoke(app, ["verify", str(tmp_path)])

    assert result.exit_code == 1
    assert "not usable" in result.stdout
    assert "1 usable" in result.stdout


def test_verify_json(tmp_path: Path, isolated_log: Path) -> None:
    path = tag_flac(
        write_flac(tmp_path / "song.flac", seconds=30.0), title="Halo", artist="Beyoncé"
    )

    result = runner.invoke(app, ["verify", str(path), "--json"])

    assert result.exit_code == 0, result.stdout
    (payload,) = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["format"] == "FLAC"
    assert payload["title"] == "Halo"
    assert payload["duration_seconds"] == pytest.approx(30.0, abs=0.01)


def test_verify_without_files_is_rejected(tmp_path: Path, isolated_log: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()

    result = runner.invoke(app, ["verify", str(empty)])

    assert result.exit_code == 1
    assert "nothing to check" in result.stderr


def test_run_skips_tracks_already_in_the_output_directory(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    existing = tmp_path / "out" / "Beyoncé" / "I Am... Sasha Fierce" / "03 - Halo.flac"
    write_flac(existing, seconds=261.0)

    backend = FakeBackend(
        [TorrentFile(index=2, name="Album/03 - Halo.flac", size=12)],
        [make_status(state=TorrentState.COMPLETED, progress=1.0, save_path=tmp_path / "scratch")],
    )
    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [SINGLE]}))
    monkeypatch.setattr("flacdl.cli._build_backend", lambda config: backend)

    result = runner.invoke(app, ["--config", str(config), "run"])

    assert result.exit_code == 0, result.stdout
    assert "skipped" in result.stdout
    assert backend.added == []  # nothing was downloaded


def test_run_flags_a_bad_download(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    scratch = tmp_path / "scratch" / "downloads"
    broken = scratch / "Album/03 - Halo.flac"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_bytes(b"not audio at all")

    backend = FakeBackend(
        [TorrentFile(index=2, name="Album/03 - Halo.flac", size=12)],
        [make_status(state=TorrentState.COMPLETED, progress=1.0, save_path=scratch)],
    )
    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [SINGLE]}))
    monkeypatch.setattr("flacdl.cli._build_backend", lambda config: backend)

    result = runner.invoke(app, ["--config", str(config), "run"])

    assert result.exit_code == 1
    assert "verification failed" in result.stdout


# --------------------------------------------------------------------------------------
# Manifest and interactive selection (Milestone 7)
# --------------------------------------------------------------------------------------
def test_run_writes_a_json_manifest(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    backend = downloadable_backend(tmp_path)
    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [SINGLE]}))
    monkeypatch.setattr("flacdl.cli._build_backend", lambda config: backend)
    manifest = tmp_path / "reports" / "run.json"

    result = runner.invoke(app, ["--config", str(config), "run", "--manifest", str(manifest)])

    assert result.exit_code == 0, result.stdout
    assert manifest.is_file()
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert payload["summary"]["downloaded"] == 1
    assert payload["tracks"][0]["title"] == "Halo"
    assert payload["tracks"][0]["source"] == "1337x"
    assert payload["tracks"][0]["output_path"].endswith("03 - Halo.flac")


def test_run_writes_a_csv_manifest(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    _use_provider(monkeypatch, FakeSearchProvider())  # nothing found
    manifest = tmp_path / "run.csv"

    result = runner.invoke(
        app,
        ["--config", str(config), "run", "--dry-run", "--manifest", str(manifest)],
    )

    assert result.exit_code == 0, result.stdout
    text = manifest.read_text(encoding="utf-8")
    assert text.startswith("index,artist,title")
    assert "unavailable" in text


def test_run_reports_an_unwritable_manifest(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    _use_provider(monkeypatch, FakeSearchProvider())

    result = runner.invoke(
        app,
        ["--config", str(config), "run", "--dry-run", "--manifest", str(tmp_path / "run.xml")],
    )

    assert "cannot write manifest" in result.stderr


def test_interactive_is_ignored_without_a_terminal(
    tmp_path: Path, isolated_log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_run_config(tmp_path)
    backend = downloadable_backend(tmp_path)
    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [SINGLE]}))
    monkeypatch.setattr("flacdl.cli._build_backend", lambda config: backend)

    result = runner.invoke(app, ["--config", str(config), "run", "--interactive"])

    assert result.exit_code == 0, result.stdout
    assert "not a terminal" in result.stderr
    assert len(backend.added) == 1  # it did not block waiting for input


def test_chooser_prompt_selects_by_number(monkeypatch: pytest.MonkeyPatch) -> None:
    from flacdl.cli import _make_chooser
    from flacdl.config import AppConfig
    from flacdl.search.matcher import decide

    class FakeStdin:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("flacdl.cli.sys.stdin", FakeStdin())
    answers = iter(["2"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    decision = decide(SINGLE_TRACK, [SINGLE, SECOND_BEST], options=None)
    chooser = _make_chooser(AppConfig(), interactive=True)
    assert chooser is not None

    picked = chooser(SINGLE_TRACK, [c for c in decision.candidates if c.accepted])

    assert picked is not None
    assert picked.result.torrent_id == SECOND_BEST.torrent_id


def test_chooser_prompt_accepts_automatic_and_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    from flacdl.cli import _make_chooser
    from flacdl.config import AppConfig
    from flacdl.search.matcher import decide

    class FakeStdin:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("flacdl.cli.sys.stdin", FakeStdin())
    monkeypatch.setattr("builtins.input", lambda prompt="": "a")
    decision = decide(SINGLE_TRACK, [SINGLE, SECOND_BEST], options=None)
    candidates = [c for c in decision.candidates if c.accepted]
    chooser = _make_chooser(AppConfig(), interactive=True)
    assert chooser is not None

    assert chooser(SINGLE_TRACK, candidates) is candidates[0]

    monkeypatch.setattr("builtins.input", lambda prompt="": "s")
    assert chooser(SINGLE_TRACK, candidates) is None


def test_interactive_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from flacdl.cli import _make_chooser
    from flacdl.config import AppConfig

    class FakeStdin:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("flacdl.cli.sys.stdin", FakeStdin())
    assert _make_chooser(AppConfig(), interactive=False) is None

    config = AppConfig()
    config.matching.interactive = True
    assert _make_chooser(config, interactive=False) is not None


# --------------------------------------------------------------------------------------
# Entry point and remaining CLI branches (Milestone 8)
# --------------------------------------------------------------------------------------
def test_python_m_flacdl_entry_point(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import runpy

    monkeypatch.setattr("sys.argv", ["flacdl", "--version"])

    with pytest.raises(SystemExit) as excinfo:
        runpy.run_module("flacdl", run_name="__main__")

    assert excinfo.value.code == 0
    assert "flacdl" in capsys.readouterr().out


def test_search_show_rejected(
    tmp_path: Path, isolated_log: Path, search_csv: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lossy = TorrentResult(name="Beyonce - Halo [MP3 320]", torrent_id="mp3", seeders=50)
    _use_provider(monkeypatch, FakeSearchProvider({"Beyoncé Halo": [lossy]}))

    result = runner.invoke(
        app,
        [
            "--config",
            str(tmp_path / "config.toml"),
            "search",
            "--csv",
            str(search_csv),
            "--show-rejected",
        ],
    )

    assert result.exit_code == 0, result.stdout
    assert "rejected" in result.stdout
    assert "lossy" in result.stdout


def test_status_rejects_an_unknown_filter(tmp_path: Path, isolated_log: Path) -> None:
    config = write_run_config(tmp_path)

    result = runner.invoke(app, ["--config", str(config), "status", "--status", "nonsense"])

    assert result.exit_code != 0


def test_chooser_reprompts_on_invalid_input(monkeypatch: pytest.MonkeyPatch) -> None:
    from flacdl.cli import _make_chooser
    from flacdl.config import AppConfig
    from flacdl.search.matcher import decide

    class FakeStdin:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("flacdl.cli.sys.stdin", FakeStdin())
    answers = iter(["9", "nope", "2"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))

    decision = decide(SINGLE_TRACK, [SINGLE, SECOND_BEST], options=None)
    chooser = _make_chooser(AppConfig(), interactive=True)
    assert chooser is not None

    picked = chooser(SINGLE_TRACK, [c for c in decision.candidates if c.accepted])

    assert picked is not None and picked.result.torrent_id == SECOND_BEST.torrent_id

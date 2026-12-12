"""Tests for configuration loading, validation and persistence."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from flacdl.config import (
    AppConfig,
    apply_overrides,
    default_config_path,
    dump_config,
    env_overrides,
    load_config,
    read_config_file,
    render_default_config,
    resolve_config_path,
    save_config,
    to_toml,
    write_default_config,
)
from flacdl.errors import ConfigError

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(tmp_path: Path, text: str, name: str = "config.toml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_are_typed_and_expanded() -> None:
    config = AppConfig()

    assert isinstance(config.general.csv_path, Path)
    assert str(config.general.csv_path).startswith(str(Path.home()))
    assert "~" not in str(config.general.download_dir)
    assert config.general.log_level == "INFO"
    assert config.search.provider == "1337x"
    assert config.search.fallback_providers == ("thepiratebay",)
    assert config.search.min_match_score == 75.0
    assert config.downloads.backend == "qbittorrent"
    assert config.database.path.suffix == ".db"


def test_fallback_providers_are_normalised_and_validated(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        '[search]\nprovider = "thepiratebay"\nfallback_providers = ["ThePirateBay", "1337x"]\n',
    )

    config = read_config_file(path)

    assert config.search.provider == "thepiratebay"
    assert config.search.fallback_providers == ("thepiratebay", "1337x")


def test_unknown_fallback_provider_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, '[search]\nfallback_providers = ["rarbg"]\n')

    with pytest.raises(ConfigError, match="unknown search provider"):
        read_config_file(path)


def test_fallback_providers_accept_a_single_string(tmp_path: Path) -> None:
    path = _write(tmp_path, '[search]\nfallback_providers = "thepiratebay"\n')

    assert read_config_file(path).search.fallback_providers == ("thepiratebay",)


def test_default_config_path_uses_platform_config_dir() -> None:
    assert default_config_path().name == "config.toml"
    assert "flacdl" in str(default_config_path())


def test_rendered_template_round_trips_to_defaults() -> None:
    text = render_default_config()

    assert "{artist}" in text  # naming placeholders stay literal
    assert "$" not in text  # every substitution happened

    parsed = AppConfig.model_validate(tomllib.loads(text))
    assert parsed == AppConfig()


def test_example_config_stays_in_sync_with_defaults() -> None:
    example = REPO_ROOT / "config.example.toml"

    assert example.is_file(), "config.example.toml should be checked in"
    assert read_config_file(example) == AppConfig()


def test_file_values_override_defaults(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        """
        [general]
        download_dir = "~/Music/Other"

        [search]
        min_seeders = 7
        min_match_score = 90
        """,
    )

    config = read_config_file(path)

    assert config.search.min_seeders == 7
    assert config.search.min_match_score == 90.0
    assert config.general.download_dir == Path.home() / "Music" / "Other"


def test_invalid_toml_reports_the_file(tmp_path: Path) -> None:
    path = _write(tmp_path, "this is not = = toml\n")

    with pytest.raises(ConfigError, match="invalid TOML") as excinfo:
        read_config_file(path)

    assert str(path) in str(excinfo.value)


def test_missing_file_reports_the_path(tmp_path: Path) -> None:
    path = tmp_path / "gone.toml"

    with pytest.raises(ConfigError, match="cannot read"):
        read_config_file(path)


@pytest.mark.parametrize(
    ("snippet", "expected_location"),
    [
        ("[search]\nmax_results = 0\n", "search.max_results"),
        ("[search]\nmin_seeders = -1\n", "search.min_seeders"),
        ("[search]\nmin_match_score = 101\n", "search.min_match_score"),
        ('[search]\nprovider = "rarbg"\n', "search.provider"),
        ("[search]\nsearch_timeout = 0\n", "search.search_timeout"),
        ('[general]\nlog_level = "LOUD"\n', "general.log_level"),
        ('[general]\ncsv_path = ""\n', "general.csv_path"),
        ("[downloads]\nmax_concurrent_downloads = 0\n", "downloads.max_concurrent_downloads"),
        ('[downloads]\nbackend = "transmission"\n', "downloads.backend"),
        ('[downloads]\nurl = "localhost:8080"\n', "downloads.url"),
        (
            '[downloads]\nselective_fallback = "explode"\n',
            "downloads.selective_fallback",
        ),
        ("[matching]\nduration_tolerance_seconds = -1\n", "matching.duration_tolerance_seconds"),
        ('[downloads.naming]\ntemplate = "{bogus}/{title}"\n', "template"),
        ('[downloads.naming]\ntemplate = "{title"\n', "template"),
        ('[notifications]\nenabled = "sometimes"\n', "notifications.enabled"),
    ],
)
def test_invalid_values_are_rejected_with_location(
    tmp_path: Path, snippet: str, expected_location: str
) -> None:
    path = _write(tmp_path, snippet)

    with pytest.raises(ConfigError) as excinfo:
        read_config_file(path)

    message = str(excinfo.value)
    assert expected_location in message, message
    assert str(path) in message


def test_unknown_keys_are_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, "[search]\nmin_seedrs = 3\n")

    with pytest.raises(ConfigError, match="min_seedrs"):
        read_config_file(path)


def test_unknown_section_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, "[searchh]\nmin_seeders = 3\n")

    with pytest.raises(ConfigError, match="searchh"):
        read_config_file(path)


def test_valid_naming_template_placeholders(tmp_path: Path) -> None:
    template = "{artist}/{album}/{disc_number}{track_number} {title} [{year}]{ext}"
    path = _write(tmp_path, f'[downloads.naming]\ntemplate = "{template}"\n')

    config = read_config_file(path)

    assert "{disc_number}" in config.naming.template


def test_format_specs_in_the_template_are_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, '[downloads.naming]\ntemplate = "{track_number:02d} - {title}"\n')

    with pytest.raises(ConfigError, match="format specs"):
        read_config_file(path)


def test_case_insensitive_enums(tmp_path: Path) -> None:
    path = _write(
        tmp_path, '[general]\nlog_level = "debug"\n[downloads]\nbackend = "qBittorrent"\n'
    )

    config = read_config_file(path)

    assert config.general.log_level == "DEBUG"
    assert config.downloads.backend == "qbittorrent"


def test_url_trailing_slash_is_trimmed(tmp_path: Path) -> None:
    path = _write(tmp_path, '[downloads]\nurl = "http://localhost:8080/"\n')

    assert read_config_file(path).downloads.url == "http://localhost:8080"


def test_write_default_config_and_refuse_overwrite(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "config.toml"

    written = write_default_config(target)
    assert written == target
    assert target.read_text(encoding="utf-8") == render_default_config()

    with pytest.raises(ConfigError, match="already exists"):
        write_default_config(target)

    write_default_config(target, force=True)
    assert read_config_file(target) == AppConfig()


def test_write_default_config_reports_unwritable_target(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")

    with pytest.raises(ConfigError, match="cannot write"):
        write_default_config(blocker / "config.toml")


def test_load_config_creates_the_file_on_first_launch(tmp_path: Path) -> None:
    path = tmp_path / "cfg" / "config.toml"

    config = load_config(path, environ={})

    assert path.is_file()
    assert config == AppConfig()


def test_load_config_can_refuse_to_create(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.toml", create_if_missing=False, environ={})


def test_environment_overrides(tmp_path: Path) -> None:
    path = _write(tmp_path, "[search]\nmin_seeders = 5\n")
    environ = {
        "FLACDL__SEARCH__MIN_SEEDERS": "1",
        "FLACDL__GENERAL__LOG_LEVEL": "debug",
        "FLACDL__DOWNLOADS__NAMING__SANITIZE": "false",
        "HOME": str(tmp_path),
        "UNRELATED": "ignored",
    }

    config = load_config(path, environ=environ)

    assert config.search.min_seeders == 1
    assert config.general.log_level == "DEBUG"
    assert config.downloads.naming.sanitize is False


def test_command_line_overrides_beat_file_and_environment(tmp_path: Path) -> None:
    path = _write(tmp_path, "[search]\nmin_seeders = 9\n")
    environ = {"FLACDL__SEARCH__MIN_SEEDERS": "5"}

    config = load_config(path, overrides={"search.min_seeders": 2}, environ=environ)

    assert config.search.min_seeders == 2


def test_invalid_cli_override_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, "")

    with pytest.raises(ConfigError, match="min_seeders"):
        load_config(path, overrides={"search.min_seeders": -4}, environ={})


def test_env_overrides_nesting() -> None:
    overrides = env_overrides(
        {
            "FLACDL__SEARCH__MIN_SEEDERS": "3",
            "FLACDL__DOWNLOADS__NAMING__TEMPLATE": "{title}",
            "FLACDL__": "ignored",
            "FLACDL_CONFIG": "/tmp/other.toml",
        }
    )

    assert overrides == {
        "search": {"min_seeders": "3"},
        "downloads": {"naming": {"template": "{title}"}},
    }


def test_apply_overrides_accepts_nested_data() -> None:
    config = apply_overrides(
        AppConfig(), {"search": {"min_seeders": 4}, "general": {"log_level": "ERROR"}}
    )

    assert config.search.min_seeders == 4
    assert config.general.log_level == "ERROR"


def test_apply_overrides_with_nothing_returns_same_object() -> None:
    config = AppConfig()

    assert apply_overrides(config, None) is config
    assert apply_overrides(config, {}) is config


def test_secrets_are_never_written_by_default() -> None:
    config = AppConfig()
    config.downloads.password = "hunter2"  # type: ignore[assignment]

    dumped = dump_config(config)
    assert "password" not in dumped["downloads"]

    assert "hunter2" not in to_toml(config)
    assert "hunter2" not in to_toml(config, mask_secrets=True)
    assert "**********" in to_toml(config, mask_secrets=True)
    assert "hunter2" in to_toml(config, include_secrets=True)


def test_password_from_environment_is_secret(tmp_path: Path) -> None:
    path = _write(tmp_path, "")

    config = load_config(path, environ={"FLACDL__DOWNLOADS__PASSWORD": "s3cret"})

    password = config.downloads.password
    assert password is not None
    assert password.get_secret_value() == "s3cret"
    assert "s3cret" not in repr(config)


def test_save_config_round_trip(tmp_path: Path) -> None:
    config = AppConfig()
    config.search.min_seeders = 6
    config.downloads.password = "hunter2"  # type: ignore[assignment]
    target = tmp_path / "out" / "config.toml"

    save_config(config, target)

    reloaded = read_config_file(target)
    assert reloaded.search.min_seeders == 6
    assert reloaded.downloads.password is None  # secrets intentionally dropped


def test_resolve_config_path_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explicit = tmp_path / "explicit.toml"
    from_env = tmp_path / "from-env.toml"

    assert resolve_config_path(explicit, environ={}) == explicit
    assert resolve_config_path(None, environ={"FLACDL_CONFIG": str(from_env)}) == from_env
    assert resolve_config_path(None, environ={}) == default_config_path()

    monkeypatch.chdir(tmp_path)
    local = tmp_path / "flacdl.toml"
    local.write_text("", encoding="utf-8")

    assert resolve_config_path(None, environ={}) == local
    # An explicit path always wins, even over a project-local config.
    assert resolve_config_path(explicit, environ={"FLACDL_CONFIG": str(from_env)}) == explicit

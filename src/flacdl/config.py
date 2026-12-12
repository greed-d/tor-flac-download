"""Configuration loading, validation and persistence.

Design notes
------------
* Configuration is *user-authored input*, so it gets full declarative validation
  via Pydantic v2 (typed defaults, range checks, readable error messages).
* Precedence, lowest to highest: built-in defaults -> config file -> environment
  variables (``FLACDL__SECTION__KEY``) -> command-line overrides.
* Paths are stored as :class:`pathlib.Path` and expanded (``~`` and ``$VARS``) at
  validation time. ``validate_default=True`` guarantees even built-in defaults are
  expanded, so callers never see a raw ``"~/..."`` string.
* Unknown keys are rejected (``extra="forbid"``) so typos surface immediately
  instead of being silently ignored.
"""

from __future__ import annotations

import os
import string
import tomllib
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Final

import tomli_w
from platformdirs import user_cache_path, user_config_path, user_data_path, user_log_path
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
)

from flacdl.errors import ConfigError

__all__ = [
    "APP_NAME",
    "DEFAULT_CONFIG_TEMPLATE",
    "ENV_CONFIG_VAR",
    "ENV_OVERRIDE_PREFIX",
    "NAMING_PLACEHOLDERS",
    "SEARCH_CATEGORIES",
    "AppConfig",
    "DatabaseConfig",
    "DownloadConfig",
    "GeneralConfig",
    "LogLevel",
    "MatchingConfig",
    "MetadataConfig",
    "NamingConfig",
    "NotificationsConfig",
    "SearchConfig",
    "SearchProvider",
    "SelectiveFallback",
    "TorrentBackend",
    "WeightsConfig",
    "apply_overrides",
    "default_config_path",
    "default_database_path",
    "default_log_path",
    "default_temp_dir",
    "dump_config",
    "load_config",
    "read_config_file",
    "render_default_config",
    "resolve_config_path",
    "save_config",
    "to_toml",
    "write_default_config",
]

APP_NAME: Final = "flacdl"

#: Environment variable holding an alternative config path.
ENV_CONFIG_VAR: Final = "FLACDL_CONFIG"

#: Prefix for per-key environment overrides, e.g. ``FLACDL__SEARCH__MIN_SEEDERS``.
ENV_OVERRIDE_PREFIX: Final = "FLACDL__"

#: Placeholders allowed inside ``downloads.naming.template``.
NAMING_PLACEHOLDERS: Final[frozenset[str]] = frozenset(
    {
        "album",
        "album_artist",
        "artist",
        "disc_number",
        "ext",
        "isrc",
        "spotify_id",
        "title",
        "track_number",
        "year",
    }
)

#: 1337x categories accepted by ``search.category``.
SEARCH_CATEGORIES: Final[frozenset[str]] = frozenset(
    {"anime", "apps", "documentaries", "games", "movies", "music", "other", "tv", "xxx"}
)


# --------------------------------------------------------------------------------------
# Path helpers
# --------------------------------------------------------------------------------------
def _expand_path(value: Path) -> Path:
    """Expand ``~`` and environment variables, then normalise."""
    text = os.path.expandvars(str(value))
    return Path(text).expanduser()


def _reject_empty(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        raise ValueError("path must not be empty")
    return value


_Path = Annotated[Path, BeforeValidator(_reject_empty), AfterValidator(_expand_path)]


def default_config_path() -> Path:
    """Default location of the configuration file (``$XDG_CONFIG_HOME/flacdl``)."""
    return user_config_path(APP_NAME) / "config.toml"


def default_database_path() -> Path:
    """Default location of the SQLite state database."""
    return user_data_path(APP_NAME) / "library.db"


def default_log_path() -> Path:
    """Default location of the log file."""
    return user_log_path(APP_NAME) / "flacdl.log"


def default_temp_dir() -> Path:
    """Default scratch directory for in-progress downloads."""
    return user_cache_path(APP_NAME)


# --------------------------------------------------------------------------------------
# Enumerations
# --------------------------------------------------------------------------------------
class LogLevel(StrEnum):
    """Accepted log levels (case-insensitive in the config file)."""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class SearchProvider(StrEnum):
    """Supported torrent search providers."""

    X1337 = "1337x"
    THEPIRATEBAY = "thepiratebay"


class TorrentBackend(StrEnum):
    """Supported BitTorrent backends."""

    QBITTORRENT = "qbittorrent"
    #: Declared for forward compatibility; implemented in a later milestone.
    LIBTORRENT = "libtorrent"


class SelectiveFallback(StrEnum):
    """What to do when the backend cannot download a single file selectively."""

    #: Download the whole torrent and keep the requested track.
    DOWNLOAD_ALL = "download_all"
    #: Give up on the track and mark it failed.
    FAIL = "fail"


# --------------------------------------------------------------------------------------
# Base model
# --------------------------------------------------------------------------------------
class _Base(BaseModel):
    """Shared Pydantic configuration for every settings section."""

    model_config = ConfigDict(
        extra="forbid",
        validate_default=True,
        validate_assignment=True,
        str_strip_whitespace=True,
    )


# --------------------------------------------------------------------------------------
# Sections
# --------------------------------------------------------------------------------------
class GeneralConfig(_Base):
    """Paths and process-wide behaviour."""

    csv_path: _Path = Path("~/Music/playlist.csv")
    download_dir: _Path = Path("~/Music/FLAC")
    temp_dir: _Path = Field(default_factory=default_temp_dir)
    log_level: LogLevel = LogLevel.INFO
    log_file: _Path = Field(default_factory=default_log_path)
    log_json: bool = False

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: Any) -> Any:
        return value.upper() if isinstance(value, str) else value


class SearchConfig(_Base):
    """How 1337x is queried and when a result is good enough."""

    provider: SearchProvider = SearchProvider.X1337
    #: Providers tried in order when the primary one is blocked or unreachable.
    fallback_providers: tuple[str, ...] = ("thepiratebay",)
    #: How many search results to fetch per query.
    max_results: int = Field(20, ge=1, le=200)
    #: Minimum 0-100 confidence score required to accept a candidate.
    min_match_score: float = Field(75.0, ge=0.0, le=100.0)
    #: Weight FLAC/lossless releases more heavily.
    prefer_flac: bool = True
    #: If no individual-track release scores well enough, also search the album.
    allow_album_search: bool = True
    #: Reject candidates with fewer seeders than this.
    min_seeders: int = Field(2, ge=0)
    #: Timeout for a single provider request, in seconds.
    search_timeout: float = Field(30.0, gt=0.0)
    #: Minimum delay between provider requests, in seconds (rate limiting).
    request_delay: float = Field(1.5, ge=0.0)
    #: Retries per request before giving up on a track.
    max_retries: int = Field(3, ge=0, le=10)
    #: 1337x category used for searches.
    category: str = "music"

    @field_validator("provider", mode="before")
    @classmethod
    def _normalise_provider(cls, value: Any) -> Any:
        return value.lower() if isinstance(value, str) else value

    @field_validator("fallback_providers", mode="before")
    @classmethod
    def _normalise_fallback_providers(cls, value: Any) -> Any:
        if value is None:
            return ()
        if isinstance(value, str):
            value = [value]
        return tuple(str(item).strip().lower() for item in value)

    @field_validator("fallback_providers")
    @classmethod
    def _validate_fallback_providers(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        allowed = {provider.value for provider in SearchProvider}
        unknown = [name for name in value if name not in allowed]
        if unknown:
            names = ", ".join(sorted(allowed))
            raise ValueError(f"unknown search provider(s) {', '.join(unknown)}; allowed: {names}")
        return tuple(dict.fromkeys(value))

    @field_validator("category")
    @classmethod
    def _validate_category(cls, value: str) -> str:
        normalised = value.strip().lower()
        if normalised not in SEARCH_CATEGORIES:
            allowed = ", ".join(sorted(SEARCH_CATEGORIES))
            raise ValueError(f"unknown 1337x category {value!r}; allowed: {allowed}")
        return normalised


class WeightsConfig(_Base):
    """Relative weights (not percentages) used by the matching scorer.

    Weights are normalised at scoring time, so they may sum to anything; only
    their *ratios* matter. Set one to ``0`` to ignore that signal entirely.
    """

    title: float = Field(35.0, ge=0.0)
    artist: float = Field(25.0, ge=0.0)
    album: float = Field(15.0, ge=0.0)
    format: float = Field(15.0, ge=0.0)
    year: float = Field(5.0, ge=0.0)
    seeders: float = Field(5.0, ge=0.0)
    contains_track: float = Field(20.0, ge=0.0)


class MatchingConfig(_Base):
    """How torrents and files inside them are matched to requested tracks."""

    prefer_individual_tracks: bool = True
    allow_album_downloads: bool = True
    match_by_duration: bool = True
    #: Allowed difference between requested and actual duration, in seconds.
    duration_tolerance_seconds: float = Field(5.0, ge=0.0)
    ignore_case: bool = True
    normalize_filenames: bool = True
    #: Ask before downloading when several candidates score almost the same.
    interactive: bool = False
    #: How close (in confidence points) counts as "almost the same".
    interactive_score_margin: float = Field(5.0, ge=0.0, le=100.0)
    weights: WeightsConfig = Field(default_factory=WeightsConfig)


class NamingConfig(_Base):
    """Output path layout for completed tracks."""

    template: str = "{artist}/{album}/{track_number} - {title}"
    #: Strip characters that are unsafe in filenames (``/``, ``:``, control chars).
    sanitize: bool = True
    #: Truncate individual path segments to this length.
    max_filename_length: int = Field(180, ge=32, le=255)

    @field_validator("template")
    @classmethod
    def _validate_template(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("template must not be empty")
        try:
            parsed = list(string.Formatter().parse(value))
        except ValueError as exc:  # unbalanced braces
            raise ValueError(f"invalid template: {exc}") from exc
        for _literal, field_name, _spec, _conversion in parsed:
            if field_name is None:
                continue
            root = field_name.split(".")[0].split("[")[0]
            if root not in NAMING_PLACEHOLDERS:
                allowed = ", ".join(sorted(NAMING_PLACEHOLDERS))
                raise ValueError(f"unknown placeholder {root!r}; allowed: {allowed}")
            if _spec:
                raise ValueError(
                    f"format specs are not supported in {field_name!r}; "
                    "flacdl pads track numbers itself"
                )
        return value


class DownloadConfig(_Base):
    """BitTorrent backend and download behaviour."""

    backend: TorrentBackend = TorrentBackend.QBITTORRENT
    #: Base URL of the qBittorrent Web API.
    url: str = "http://localhost:8080"
    username: str = "admin"
    #: Password; prefer the ``FLACDL__DOWNLOADS__PASSWORD`` environment variable.
    password: SecretStr | None = None
    max_concurrent_downloads: int = Field(2, ge=1, le=10)
    #: Download only the requested file(s) inside a multi-file torrent.
    selective_download: bool = True
    #: Behaviour when the backend cannot do selective downloads.
    selective_fallback: SelectiveFallback = SelectiveFallback.DOWNLOAD_ALL
    #: Keep seeding after the track completes.
    keep_seeding: bool = False
    remove_torrent_after_completion: bool = True
    #: Verify that downloaded files are real, readable FLAC.
    verify_flac: bool = True
    #: Skip tracks whose file already exists in ``general.download_dir``.
    detect_duplicates: bool = True
    #: Abort a download that makes no progress for this many seconds.
    stall_timeout_seconds: float = Field(300.0, gt=0.0)
    #: Hard limit on a single download, in seconds.
    download_timeout_seconds: float = Field(3600.0, gt=0.0)
    #: Refuse to start a download with less free space than this.
    min_free_space_gb: float = Field(5.0, ge=0.0)
    #: How often to poll the backend for progress, in seconds.
    poll_interval_seconds: float = Field(2.0, gt=0.0)
    naming: NamingConfig = Field(default_factory=NamingConfig)

    @field_validator("backend", mode="before")
    @classmethod
    def _normalise_backend(cls, value: Any) -> Any:
        return value.lower() if isinstance(value, str) else value

    @field_validator("selective_fallback", mode="before")
    @classmethod
    def _normalise_fallback(cls, value: Any) -> Any:
        return value.lower() if isinstance(value, str) else value

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError(f"url must start with http:// or https:// (got {value!r})")
        return value.rstrip("/")


class MetadataConfig(_Base):
    """Tag handling for completed FLAC files."""

    preserve_original_tags: bool = True
    write_missing_tags: bool = False


class DatabaseConfig(_Base):
    """SQLite state database."""

    path: _Path = Field(default_factory=default_database_path)


class NotificationsConfig(_Base):
    """Desktop notifications (implemented in a later milestone)."""

    enabled: bool = False


class AppConfig(_Base):
    """Root configuration object."""

    general: GeneralConfig = Field(default_factory=GeneralConfig)
    search: SearchConfig = Field(default_factory=SearchConfig)
    matching: MatchingConfig = Field(default_factory=MatchingConfig)
    downloads: DownloadConfig = Field(default_factory=DownloadConfig)
    metadata: MetadataConfig = Field(default_factory=MetadataConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)

    @property
    def naming(self) -> NamingConfig:
        """Shortcut to ``downloads.naming``."""
        return self.downloads.naming


# --------------------------------------------------------------------------------------
# Serialisation
# --------------------------------------------------------------------------------------
def dump_config(
    config: AppConfig,
    *,
    include_secrets: bool = False,
    mask_secrets: bool = False,
) -> dict[str, Any]:
    """Convert a config to plain TOML-compatible data.

    Secrets are dropped by default so that generated or saved files never contain
    a password. Pass ``include_secrets=True`` to write the real value, or
    ``mask_secrets=True`` to write a placeholder (used for ``config show``).
    """
    data: dict[str, Any] = config.model_dump(mode="json", exclude_none=True)
    password = config.downloads.password
    downloads = data.get("downloads", {})
    if password is not None:
        if include_secrets:
            downloads["password"] = password.get_secret_value()
        elif mask_secrets:
            downloads["password"] = "**********"
        else:
            downloads.pop("password", None)
    return data


def to_toml(
    config: AppConfig,
    *,
    include_secrets: bool = False,
    mask_secrets: bool = False,
) -> str:
    """Render a config as TOML text."""
    return tomli_w.dumps(
        dump_config(config, include_secrets=include_secrets, mask_secrets=mask_secrets)
    )


#: Commented template written on first launch and by ``flacdl config init``.
#:
#: Uses :class:`string.Template` ``$placeholders`` (not ``str.format`` braces) so
#: that the ``{artist}``-style naming placeholders below stay literal. Paths are
#: substituted from the real platform defaults by :func:`render_default_config`,
#: so this file stays portable across Linux/macOS/Windows.
DEFAULT_CONFIG_TEMPLATE: Final[str] = """\
# flacdl configuration
# -------------------
# Generated by `flacdl config init`; the values below are the built-in defaults.
#
# Any key can be overridden by an environment variable of the form
# FLACDL__SECTION__KEY, e.g. FLACDL__SEARCH__MIN_SEEDERS=1 or
# FLACDL__DOWNLOADS__PASSWORD=secret. An alternative config file can be selected
# with --config or the FLACDL_CONFIG environment variable.

[general]
# Exportify (Spotify playlist) CSV to process.
csv_path = "$csv_path"
# Where downloaded FLAC files are placed.
download_dir = "$download_dir"
# Scratch space for in-progress torrents.
temp_dir = "$temp_dir"
# DEBUG | INFO | WARNING | ERROR | CRITICAL
log_level = "INFO"
# Log file for debugging.
log_file = "$log_file"
# One JSON object per log line, for log shipping.
log_json = false

[search]
provider = "1337x"
# Tried in order when the primary provider is blocked or unreachable.
fallback_providers = ["thepiratebay"]
max_results = 20
# Minimum match confidence (0-100) required to accept a torrent.
min_match_score = 75.0
prefer_flac = true
allow_album_search = true
min_seeders = 2
search_timeout = 30.0
# Minimum delay between 1337x requests, in seconds.
request_delay = 1.5
max_retries = 3
category = "music"

[matching]
prefer_individual_tracks = true
allow_album_downloads = true
match_by_duration = true
duration_tolerance_seconds = 5.0
ignore_case = true
normalize_filenames = true
# Ask before downloading when several candidates score almost the same.
interactive = false
# Confidence points within which candidates count as "almost the same".
interactive_score_margin = 5.0

# Relative importance of each scoring signal; only the ratios matter.
[matching.weights]
title = 35.0
artist = 25.0
album = 15.0
format = 15.0
year = 5.0
seeders = 5.0
contains_track = 20.0

[downloads]
# qbittorrent (libtorrent is planned, not yet implemented).
backend = "qbittorrent"
# Base URL of the qBittorrent Web API.
url = "http://localhost:8080"
username = "admin"
# Setting a password here stores it in plain text; prefer
# FLACDL__DOWNLOADS__PASSWORD instead.
# password = "hunter2"
max_concurrent_downloads = 2
# Download only the requested file(s) from a multi-file torrent.
selective_download = true
# What to do when the backend cannot download single files: download_all | fail.
selective_fallback = "download_all"
keep_seeding = false
remove_torrent_after_completion = true
verify_flac = true
# Look for the track in general.download_dir before downloading it.
detect_duplicates = true
stall_timeout_seconds = 300.0
download_timeout_seconds = 3600.0
min_free_space_gb = 5.0
poll_interval_seconds = 2.0

# Output path layout. Placeholders: {artist} {album_artist} {album} {title}
# {track_number} {disc_number} {year} {isrc} {spotify_id} {ext}
[downloads.naming]
template = "{artist}/{album}/{track_number} - {title}"
sanitize = true
max_filename_length = 180

[metadata]
preserve_original_tags = true
write_missing_tags = false

[database]
path = "$database_path"

[notifications]
enabled = false
"""


def _portable_path(path: Path) -> str:
    """Render a path as ``~/...`` when it lives inside the user's home directory."""
    try:
        relative = path.relative_to(Path.home())
    except ValueError:
        return str(path)
    return f"~/{relative}"


def render_default_config() -> str:
    """Return the commented default config with this platform's real paths."""
    defaults = AppConfig()
    return string.Template(DEFAULT_CONFIG_TEMPLATE).substitute(
        csv_path=_portable_path(defaults.general.csv_path),
        download_dir=_portable_path(defaults.general.download_dir),
        temp_dir=_portable_path(defaults.general.temp_dir),
        log_file=_portable_path(defaults.general.log_file),
        database_path=_portable_path(defaults.database.path),
    )


# --------------------------------------------------------------------------------------
# Loading and saving
# --------------------------------------------------------------------------------------
def format_validation_error(error: ValidationError, *, source: str | None = None) -> str:
    """Render a Pydantic validation error as one readable line per problem."""
    prefix = f"{source}: " if source else ""
    lines = []
    for issue in error.errors():
        location = ".".join(str(part) for part in issue["loc"]) or "<root>"
        lines.append(f"{prefix}{location}: {issue['msg']}")
    return "\n".join(lines)


def _validate_config(data: Mapping[str, Any], *, source: str | None = None) -> AppConfig:
    try:
        return AppConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(format_validation_error(exc, source=source)) from exc


def read_config_file(path: Path) -> AppConfig:
    """Read and validate a TOML config file."""
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    return _validate_config(data, source=str(path))


def write_default_config(path: Path, *, force: bool = False) -> Path:
    """Write the commented default config, refusing to clobber unless forced."""
    target = _expand_path(path)
    if target.exists() and not force:
        raise ConfigError(f"configuration file already exists: {target} (use --force to overwrite)")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render_default_config(), encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot write {target}: {exc}") from exc
    return target


def save_config(
    config: AppConfig,
    path: Path,
    *,
    include_secrets: bool = False,
) -> Path:
    """Write an existing config object back to disk as TOML."""
    target = _expand_path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(to_toml(config, include_secrets=include_secrets), encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot write {target}: {exc}") from exc
    return target


def resolve_config_path(
    explicit: Path | str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Work out which config file to use.

    Order: explicit argument -> ``$FLACDL_CONFIG`` -> ``./flacdl.toml`` (project
    local, only if it exists) -> platform default.
    """
    env = os.environ if environ is None else environ
    if explicit is not None:
        return _expand_path(Path(explicit))
    from_env = env.get(ENV_CONFIG_VAR)
    if from_env:
        return _expand_path(Path(from_env))
    local = Path.cwd() / "flacdl.toml"
    if local.is_file():
        return local
    return default_config_path()


def _deep_merge(base: Mapping[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, value in extra.items():
        existing = merged.get(key)
        if isinstance(existing, Mapping) and isinstance(value, Mapping):
            merged[key] = _deep_merge(existing, value)
        else:
            merged[key] = value
    return merged


def _nest(overrides: Mapping[str, Any]) -> dict[str, Any]:
    """Turn dotted keys (``search.min_seeders``) into nested dicts."""
    nested: dict[str, Any] = {}
    for key, value in overrides.items():
        cursor = nested
        parts = key.split(".")
        for part in parts[:-1]:
            cursor = cursor.setdefault(part, {})
        cursor[parts[-1]] = value
    return nested


def env_overrides(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Collect ``FLACDL__SECTION__KEY`` environment variables into nested data."""
    env = os.environ if environ is None else environ
    raw: dict[str, Any] = {}
    for key, value in env.items():
        if not key.startswith(ENV_OVERRIDE_PREFIX):
            continue
        parts = [part.lower() for part in key[len(ENV_OVERRIDE_PREFIX) :].split("__") if part]
        if not parts:
            continue
        cursor = raw
        for part in parts[:-1]:
            cursor = cursor.setdefault(part, {})
        cursor[parts[-1]] = value
    return raw


def apply_overrides(
    config: AppConfig,
    overrides: Mapping[str, Any] | None,
    *,
    source: str = "overrides",
) -> AppConfig:
    """Return a new config with ``overrides`` applied.

    Keys may be dotted (``"search.min_seeders": 1``) or nested; values are
    re-validated, so an invalid override raises :class:`ConfigError` naming the key.
    """
    if not overrides:
        return config
    nested = _nest(overrides)
    merged = _deep_merge(config.model_dump(), nested)
    return _validate_config(merged, source=source)


def load_config(
    path: Path | str | None = None,
    *,
    overrides: Mapping[str, Any] | None = None,
    create_if_missing: bool = True,
    environ: Mapping[str, str] | None = None,
) -> AppConfig:
    """Load, validate and return the effective configuration.

    Precedence: defaults -> config file -> environment -> explicit ``overrides``.
    If the config file does not exist and ``create_if_missing`` is true (the
    default, per the first-launch requirement), the default file is generated.
    """
    env = os.environ if environ is None else environ
    resolved = resolve_config_path(path, environ=env)
    if resolved.is_file():
        config = read_config_file(resolved)
    elif create_if_missing:
        write_default_config(resolved)
        config = AppConfig()
    else:
        raise ConfigError(f"configuration file not found: {resolved}")

    config = apply_overrides(config, env_overrides(env), source="environment")
    return apply_overrides(config, overrides, source="command line")

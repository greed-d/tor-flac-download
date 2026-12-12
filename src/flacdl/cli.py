"""Command line interface for flacdl.

Only the commands needed to inspect and bootstrap configuration exist so far;
``run``, ``search``, ``status`` and ``retry`` are added by later milestones (see
``docs/architecture.md`` for the roadmap).
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from flacdl import __version__
from flacdl.config import (
    AppConfig,
    TorrentBackend,
    default_config_path,
    load_config,
    resolve_config_path,
    to_toml,
    write_default_config,
)
from flacdl.database import RETRYABLE_STATUSES, Library
from flacdl.errors import ConfigError, DownloadError, SearchUnavailableError
from flacdl.importers import load_playlist
from flacdl.logging_setup import configure_logging
from flacdl.metadata.audio import verify_file
from flacdl.models import Track, TrackStatus
from flacdl.report import ManifestError, write_manifest
from flacdl.search import MatchDecision, ScoredTorrent, SearchEngine
from flacdl.search.fallback import FallbackSearchProvider
from flacdl.search.providers import build_providers
from flacdl.services import Processor, TrackOutcome
from flacdl.services.processor import CandidateChooser
from flacdl.torrent import (
    DownloadBackend,
    DownloadProgress,
    QBittorrentBackend,
    TorrentDownloader,
)

__all__ = ["app"]

console = Console()
err_console = Console(stderr=True)

app = typer.Typer(
    name="flacdl",
    help="Find FLAC releases on 1337x for an Exportify playlist and download them.",
    add_completion=False,
)
config_app = typer.Typer(help="Inspect and manage the configuration.", no_args_is_help=True)
app.add_typer(config_app, name="config")
backend_app = typer.Typer(help="Inspect the BitTorrent backend.", no_args_is_help=True)
app.add_typer(backend_app, name="backend")


@dataclass(slots=True)
class CliState:
    """Per-invocation options shared by all subcommands."""

    config_path: Path | None = None
    verbosity: int = 0
    quiet: bool = False


def _state(ctx: typer.Context) -> CliState:
    state = ctx.obj
    if not isinstance(state, CliState):  # pragma: no cover - defensive
        raise RuntimeError("CLI state was not initialised")
    return state


def _console_level(state: CliState, config: AppConfig) -> str:
    """CLI flags win over the configured level."""
    if state.quiet:
        return "ERROR"
    if state.verbosity:
        return "DEBUG"
    return str(config.general.log_level)


def _load_config(state: CliState, overrides: Mapping[str, Any] | None = None) -> AppConfig:
    """Load the effective config (plus CLI overrides) and configure logging."""
    config = load_config(state.config_path, overrides=overrides, create_if_missing=True)
    configure_logging(
        _console_level(state, config),
        log_file=config.general.log_file,
        json=config.general.log_json,
    )
    return config


def _build_search_engine(config: AppConfig) -> SearchEngine:
    """Create the search engine with fallback providers (a seam for tests)."""
    providers = build_providers(config.search)
    provider = providers[0] if len(providers) == 1 else FallbackSearchProvider(providers)
    return SearchEngine(provider, search=config.search, matching=config.matching)


def _build_backend(config: AppConfig) -> DownloadBackend:
    """Create the configured BitTorrent backend (a seam for tests)."""
    if config.downloads.backend is TorrentBackend.QBITTORRENT:
        return QBittorrentBackend.from_config(config.downloads)
    raise ConfigError(
        f"backend {config.downloads.backend.value!r} is not implemented yet; "
        f"use {TorrentBackend.QBITTORRENT.value!r}"
    )


def _build_processor(
    config: AppConfig,
    engine: SearchEngine,
    backend: DownloadBackend | None,
    *,
    dry_run: bool,
    library: Library | None = None,
    skip_completed: bool = True,
    chooser: CandidateChooser | None = None,
) -> Processor:
    """Wire the pipeline for ``flacdl run``/``retry`` (a seam for tests)."""
    download_root = config.general.temp_dir / "downloads"
    downloader = (
        None
        if dry_run or backend is None
        else TorrentDownloader(
            backend,
            downloads=config.downloads,
            save_path=download_root,
            prefer_flac=config.search.prefer_flac,
        )
    )
    return Processor(
        engine,
        downloader=downloader,
        output_dir=config.general.download_dir,
        download_root=download_root,
        template=config.naming.template,
        sanitize_names=config.naming.sanitize,
        max_segment_length=config.naming.max_filename_length,
        normalize_filenames=config.matching.normalize_filenames,
        dry_run=dry_run,
        library=library,
        skip_completed=skip_completed,
        verify_files=config.downloads.verify_flac,
        detect_duplicates=config.downloads.detect_duplicates,
        duration_tolerance_seconds=config.matching.duration_tolerance_seconds,
        chooser=chooser,
        chooser_margin=config.matching.interactive_score_margin,
    )


def _open_library(config: AppConfig) -> Library:
    """Open the state database (a seam for tests)."""
    return Library(config.database.path)


def _require_backend(config: AppConfig) -> DownloadBackend:
    """Build the backend and fail fast with a readable message if it is down."""
    backend = _build_backend(config)
    try:
        version = backend.health_check()
    except DownloadError as exc:
        err_console.print(f"[red]download backend unavailable:[/] {escape(str(exc))}")
        raise typer.Exit(code=1) from exc
    console.print(
        f"[dim]backend: {escape(config.downloads.backend.value)} {escape(version)} · "
        f"output: {escape(str(config.general.download_dir))}[/]"
    )
    return backend


def _make_chooser(config: AppConfig, *, interactive: bool) -> CandidateChooser | None:
    """Interactive candidate picker, or ``None`` when input is not possible.

    Only used when several accepted candidates are within
    ``matching.interactive_score_margin`` of each other — an unambiguous match is
    never interrupted by a prompt.
    """
    if not (interactive or config.matching.interactive):
        return None
    if not sys.stdin.isatty():
        err_console.print("[dim]--interactive ignored: standard input is not a terminal[/]")
        return None

    def choose(track: Track, candidates: Sequence[ScoredTorrent]) -> ScoredTorrent | None:
        automatic = candidates[0]
        console.print(f"\n[bold]{escape(track.label)}[/] — several close matches:")
        shown = [candidate for candidate in candidates if candidate.accepted][:5]
        for number, candidate in enumerate(shown, start=1):
            console.print(
                f"  [cyan]{number}[/]  {candidate.score:5.1f}  "
                f"{escape(candidate.result.name)}  "
                f"[dim]{candidate.format_label} · {candidate.release_kind} · "
                f"{candidate.result.seeders} seeders[/]"
            )
        console.print(
            f"  [dim]enter[/] 1-{len(shown)} [dim]to choose, `a` for the automatic "
            f"pick ({automatic.score:.1f}), `s` to skip[/]"
        )
        while True:
            answer = input("selection: ").strip().lower()
            if answer in ("a", ""):
                return automatic
            if answer == "s":
                return None
            if answer.isdigit() and 1 <= int(answer) <= len(shown):
                return shown[int(answer) - 1]
            console.print("[dim]please enter a number, `a` or `s`[/]")

    return choose


def _execute(
    config: AppConfig,
    tracks: Sequence[Track],
    *,
    dry_run: bool,
    library: Library,
    skip_completed: bool = True,
    manifest: Path | None = None,
    chooser: CandidateChooser | None = None,
) -> int:
    """Run the pipeline over ``tracks`` with live progress; return an exit code."""
    engine = _build_search_engine(config)
    backend = None if dry_run else _require_backend(config)
    processor = _build_processor(
        config,
        engine,
        backend,
        dry_run=dry_run,
        library=library,
        skip_completed=skip_completed,
        chooser=chooser,
    )

    started = time.monotonic()
    aborted: SearchUnavailableError | None = None
    display = _RunDisplay(console, len(tracks), dry_run=dry_run)
    try:
        with display:
            for outcome in processor.process(
                tracks,
                on_track_start=display.on_track_start,
                on_decision=display.on_decision,
                on_progress=display.on_progress,
            ):
                display.on_outcome(outcome)
    except SearchUnavailableError as exc:
        aborted = exc

    outcomes = display.outcomes
    display.print_results()
    summary = Processor.summarise(outcomes, elapsed_seconds=time.monotonic() - started)

    if manifest is not None:
        try:
            written = write_manifest(manifest, outcomes)
        except ManifestError as exc:
            err_console.print(f"[red]cannot write manifest:[/] {escape(str(exc))}")
        else:
            console.print(f"[dim]manifest: {escape(str(written))}[/]")

    if aborted is not None:
        err_console.print(f"[red]search aborted:[/] {escape(str(aborted))}")
        err_console.print(f"[dim]stopped after {len(outcomes)} of {len(tracks)} track(s)[/]")
        return 1

    console.print(
        f"[bold]{summary.completed}[/] downloaded, [cyan]{summary.matched}[/] matched, "
        f"[dim]{summary.skipped}[/] already in library, "
        f"[yellow]{summary.unavailable}[/] unavailable, [red]{summary.failed}[/] failed "
        f"[dim](of {len(outcomes)} track(s) in {summary.elapsed_seconds:.0f}s)[/]"
    )
    return 1 if summary.failed else 0


_STATUS_STYLES: Mapping[TrackStatus, tuple[str, str]] = {
    TrackStatus.COMPLETED: ("completed", "green"),
    TrackStatus.MATCHED: ("matched", "cyan"),
    TrackStatus.UNAVAILABLE: ("unavailable", "yellow"),
    TrackStatus.FAILED: ("failed", "red"),
    TrackStatus.SKIPPED: ("skipped", "dim"),
}


def _progress_bar(fraction: float, width: int = 24) -> str:
    filled = max(0, min(width, round(fraction * width)))
    return "█" * filled + "░" * (width - filled)


class _RunDisplay:
    """Live progress for ``flacdl run`` plus a final results table."""

    def __init__(self, console: Console, total: int, *, dry_run: bool) -> None:
        self._console = console
        self._total = max(1, total)
        self._dry_run = dry_run
        self._index = 0
        self._track: Track | None = None
        self._status = "starting"
        self._progress: DownloadProgress | None = None
        self._outcomes: list[TrackOutcome] = []
        self._live = Live(self._render(), console=console, refresh_per_second=6, transient=True)

    # -- context manager ---------------------------------------------------------------
    def __enter__(self) -> _RunDisplay:
        self._live.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._live.stop()

    @property
    def outcomes(self) -> tuple[TrackOutcome, ...]:
        return tuple(self._outcomes)

    # -- progress callbacks ------------------------------------------------------------
    def on_track_start(self, track: Track, index: int) -> None:
        self._index = index + 1
        self._track = track
        self._progress = None
        self._status = "searching 1337x…"
        self._refresh()

    def on_decision(self, decision: MatchDecision) -> None:
        if decision.best is not None:
            best = decision.best
            self._status = f"matched {best.score:.1f} · {best.result.name}" + (
                "" if self._dry_run else " → downloading"
            )
        else:
            self._status = f"no match: {decision.reason}"
        self._refresh()

    def on_progress(self, progress: DownloadProgress) -> None:
        self._progress = progress
        self._refresh()

    def on_outcome(self, outcome: TrackOutcome) -> None:
        self._outcomes.append(outcome)
        self._progress = None
        self._refresh()

    # -- rendering ---------------------------------------------------------------------
    def _counts(self) -> tuple[int, int, int]:
        completed = sum(
            1 for o in self._outcomes if o.status in (TrackStatus.COMPLETED, TrackStatus.MATCHED)
        )
        unavailable = sum(1 for o in self._outcomes if o.status is TrackStatus.UNAVAILABLE)
        failed = sum(1 for o in self._outcomes if o.status is TrackStatus.FAILED)
        return completed, unavailable, failed

    def _render(self) -> Group:
        completed, unavailable, failed = self._counts()
        done = len(self._outcomes)
        header = Text.assemble(
            ("flacdl run  ", "bold"),
            (f"{done}/{self._total}", "bold cyan"),
            (f"  {_progress_bar(done / self._total, 16)}  ", "cyan"),
            ("✓ ", "green"),
            (str(completed), "green"),
            ("  - ", "yellow"),
            (str(unavailable), "yellow"),
            ("  ✗ ", "red"),
            (str(failed), "red"),
        )
        lines: list[Any] = [header]
        if self._track is not None:
            lines.append(Text(f"{self._index}/{self._total}  {self._track.label}"))
        if self._progress is not None:
            status = self._progress.status
            rate = f"{status.download_rate / 1e6:.1f} MB/s" if status.download_rate else "0 MB/s"
            eta = f"{status.eta_seconds:.0f}s" if status.eta_seconds else "—"
            lines.append(
                Text(
                    f"    {_progress_bar(status.progress)} {self._progress.percent:5.1f}%  "
                    f"{rate}  ETA {eta}  ({status.state})",
                    style="dim",
                )
            )
        else:
            lines.append(Text(f"    {self._status}", style="dim"))
        return Group(*lines)

    def _refresh(self) -> None:
        self._live.update(self._render(), refresh=True)

    # -- final report ------------------------------------------------------------------
    def print_results(self, outcomes: Sequence[TrackOutcome] | None = None) -> None:
        rows = list(outcomes if outcomes is not None else self._outcomes)
        if not rows:
            return
        table = Table(box=None, show_edge=False, pad_edge=False, header_style="bold")
        table.add_column("#", justify="right", style="dim")
        table.add_column("Track")
        table.add_column("Status")
        table.add_column("Conf", justify="right")
        table.add_column("Release")
        table.add_column("Output / reason")
        for index, outcome in enumerate(rows, start=1):
            label, colour = _STATUS_STYLES.get(outcome.status, (str(outcome.status), "white"))
            best = outcome.decision.best if outcome.decision is not None else None
            table.add_row(
                str(index),
                escape(outcome.track.label),
                f"[{colour}]{label}[/]",
                f"{outcome.confidence:.1f}" if outcome.confidence else "",
                escape(best.result.name) if best is not None else "",
                escape(outcome.detail),
            )
        self._console.print(table)


@app.callback(invoke_without_command=True)
def _callback(
    ctx: typer.Context,
    config_path: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Configuration file to use instead of the platform default.",
            show_default=False,
        ),
    ] = None,
    verbose: Annotated[
        int,
        typer.Option(
            "--verbose",
            "-v",
            count=True,
            help="Increase console log verbosity (repeatable).",
        ),
    ] = 0,
    quiet: Annotated[
        bool,
        typer.Option("--quiet", "-q", help="Only print errors on the console."),
    ] = False,
    version: Annotated[
        bool,
        typer.Option("--version", help="Show the version and exit.", is_eager=True),
    ] = False,
) -> None:
    """Global options shared by every subcommand."""
    if version:
        console.print(f"flacdl {__version__}")
        raise typer.Exit

    state = CliState(config_path=config_path, verbosity=verbose, quiet=quiet)
    ctx.obj = state
    # Provisional logging until the real config (and its log level) is known; this
    # keeps config-parse failures visible on the console.
    configure_logging("ERROR" if quiet else ("DEBUG" if verbose else "WARNING"))

    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
        raise typer.Exit


@config_app.command("show")
def config_show(
    ctx: typer.Context,
    reveal_secrets: Annotated[
        bool,
        typer.Option(
            "--reveal-secrets", help="Print the qBittorrent password instead of masking it."
        ),
    ] = False,
) -> None:
    """Print the effective configuration (defaults + file + environment)."""
    state = _state(ctx)
    config = _load_config(state)
    path = resolve_config_path(state.config_path)
    text = to_toml(config, include_secrets=reveal_secrets, mask_secrets=not reveal_secrets)
    console.print(Syntax(text, "toml", theme="ansi_dark", background_color="default"))
    err_console.print(f"[dim]effective configuration from {path}[/]")


@config_app.command("init")
def config_init(
    ctx: typer.Context,
    path: Annotated[
        Path | None,
        typer.Option("--path", help="Where to write the configuration file."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Overwrite an existing configuration file."),
    ] = False,
) -> None:
    """Write a commented default configuration file."""
    state = _state(ctx)
    target = path or state.config_path or default_config_path()
    written = write_default_config(target, force=force)
    console.print(f"[green]Wrote default configuration to[/] {written}")


@config_app.command("path")
def config_path_cmd(ctx: typer.Context) -> None:
    """Print the configuration file that would be used."""
    console.print(str(resolve_config_path(_state(ctx).config_path)))


@backend_app.command("check")
def backend_check(ctx: typer.Context) -> None:
    """Verify flacdl can talk to the configured BitTorrent backend."""
    state = _state(ctx)
    config = _load_config(state)
    backend = _build_backend(config)
    version = backend.health_check()
    console.print(
        f"[green]✓[/] {escape(config.downloads.backend.value)} reachable — "
        f"qBittorrent {escape(version)}"
    )
    save_path = config.general.temp_dir / "downloads"
    console.print(
        f"  [dim]url {escape(config.downloads.url)} · downloads land in {escape(str(save_path))}[/]"
    )


def _candidate_to_dict(candidate: ScoredTorrent) -> dict[str, Any]:
    return {
        "name": candidate.result.name,
        "torrent_id": candidate.result.torrent_id,
        "url": candidate.result.url,
        "seeders": candidate.result.seeders,
        "leechers": candidate.result.leechers,
        "size": candidate.result.size,
        "format": str(candidate.audio_format),
        "kind": str(candidate.release_kind),
        "score": round(candidate.score, 2),
        "accepted": candidate.accepted,
        "rejected_reason": candidate.rejected_reason,
        "breakdown": asdict(candidate.breakdown),
    }


def _decision_to_dict(decision: MatchDecision) -> dict[str, Any]:
    track = decision.track
    if decision.accepted:
        status = "matched"
    elif decision.error:
        status = "failed"
    else:
        status = "unavailable"
    return {
        "track": {
            "title": track.title,
            "artists": list(track.artists),
            "album": track.album,
            "release_year": track.release_year,
            "duration_seconds": track.duration_seconds,
            "spotify_id": track.spotify_id,
        },
        "status": status,
        "confidence": round(decision.confidence, 2),
        "reason": decision.reason,
        "queries": list(decision.queries),
        "selected": _candidate_to_dict(decision.best) if decision.best else None,
        "candidates": [_candidate_to_dict(candidate) for candidate in decision.candidates[:5]],
    }


def _print_decision(
    decision: MatchDecision, *, index: int, total: int, show_rejected: bool
) -> None:
    track = decision.track
    console.print(f"[dim]{index}/{total}[/] [bold]{escape(track.label)}[/]")
    if decision.best is not None:
        best = decision.best
        console.print(f"  [green]✓[/] [bold]{best.score:.1f}[/]  {escape(best.result.name)}")
        location = best.result.url or best.result.torrent_id
        console.print(
            f"    [dim]{best.format_label} · {best.release_kind} · "
            f"{best.result.seeders} seeders · {escape(location)}[/]"
        )
    else:
        status = "failed" if decision.error else "unavailable"
        colour = "red" if decision.error else "yellow"
        console.print(f"  [{colour}]{status}[/]  {escape(decision.reason)}")
    if show_rejected:
        for candidate in decision.candidates[:5]:
            status = "ok" if candidate.accepted else "rejected"
            console.print(
                f"    [dim]{status} {candidate.score:5.1f}  {escape(candidate.result.name)}"
                f" — {escape(candidate.rejected_reason or 'passes all checks')}[/]"
            )


@app.command()
def search(
    ctx: typer.Context,
    csv_path: Annotated[
        Path | None,
        typer.Option("--csv", help="Playlist CSV to search.", show_default=False),
    ] = None,
    limit: Annotated[
        int | None,
        typer.Option("--limit", min=1, max=200, help="Results fetched per query."),
    ] = None,
    min_score: Annotated[
        float | None,
        typer.Option("--min-score", min=0.0, max=100.0, help="Minimum match confidence."),
    ] = None,
    show_rejected: Annotated[
        bool,
        typer.Option("--show-rejected", help="Also show candidates that failed a check."),
    ] = False,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Search for the playlist's tracks without downloading anything."""
    state = _state(ctx)
    overrides: dict[str, Any] = {}
    if csv_path is not None:
        overrides["general.csv_path"] = csv_path
    if limit is not None:
        overrides["search.max_results"] = limit
    if min_score is not None:
        overrides["search.min_match_score"] = min_score

    config = _load_config(state, overrides)
    playlist = load_playlist(config.general.csv_path)
    if not playlist.tracks:
        source = escape(str(config.general.csv_path))
        err_console.print(f"[yellow]nothing to search:[/] no usable tracks in {source}")
        raise typer.Exit(code=1)

    for skipped in playlist.skipped:
        err_console.print(f"[dim]skipping row {skipped.row_number}: {escape(skipped.reason)}[/]")

    engine = _build_search_engine(config)
    decisions: list[MatchDecision] = []
    try:
        for decision in engine.search_playlist(playlist.tracks):
            decisions.append(decision)
            if not as_json:
                _print_decision(
                    decision,
                    index=len(decisions),
                    total=len(playlist.tracks),
                    show_rejected=show_rejected,
                )
    except SearchUnavailableError as exc:
        if as_json:
            typer.echo(json.dumps([_decision_to_dict(d) for d in decisions], indent=2))
        err_console.print(f"[red]search aborted:[/] {escape(str(exc))}")
        err_console.print(
            f"[dim]stopped after {len(decisions)} of {len(playlist.tracks)} track(s); "
            "nothing was marked unavailable[/]"
        )
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps([_decision_to_dict(d) for d in decisions], indent=2))
        return

    matched = sum(1 for decision in decisions if decision.accepted)
    failed = sum(1 for decision in decisions if decision.error)
    unavailable = len(decisions) - matched - failed
    console.print(
        f"[bold]{matched}[/] matched, [yellow]{unavailable}[/] unavailable, "
        f"[red]{failed}[/] failed (of {len(decisions)} track(s))"
    )


@app.command()
def run(
    ctx: typer.Context,
    csv_path: Annotated[
        Path | None,
        typer.Option("--csv", help="Playlist CSV to process.", show_default=False),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option("--output", help="Directory for finished tracks."),
    ] = None,
    limit: Annotated[
        int | None,
        typer.Option("--limit", min=1, max=200, help="Results fetched per query."),
    ] = None,
    min_score: Annotated[
        float | None,
        typer.Option("--min-score", min=0.0, max=100.0, help="Minimum match confidence."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Search and match only; download nothing."),
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Re-download tracks already marked completed."),
    ] = False,
    manifest: Annotated[
        Path | None,
        typer.Option(
            "--manifest",
            help="Write a run report (.json, .jsonl or .csv).",
            show_default=False,
        ),
    ] = None,
    interactive: Annotated[
        bool,
        typer.Option(
            "--interactive", "-i", help="Ask when several candidates score almost the same."
        ),
    ] = False,
) -> None:
    """Download the playlist, one requested track at a time."""
    state = _state(ctx)
    overrides: dict[str, Any] = {}
    if csv_path is not None:
        overrides["general.csv_path"] = csv_path
    if output is not None:
        overrides["general.download_dir"] = output
    if limit is not None:
        overrides["search.max_results"] = limit
    if min_score is not None:
        overrides["search.min_match_score"] = min_score

    config = _load_config(state, overrides)
    playlist = load_playlist(config.general.csv_path)
    if not playlist.tracks:
        source = escape(str(config.general.csv_path))
        err_console.print(f"[yellow]nothing to do:[/] no usable tracks in {source}")
        raise typer.Exit(code=1)
    for skipped in playlist.skipped:
        err_console.print(f"[dim]skipping row {skipped.row_number}: {escape(skipped.reason)}[/]")

    chooser = _make_chooser(config, interactive=interactive)
    with _open_library(config) as library:
        exit_code = _execute(
            config,
            playlist.tracks,
            dry_run=dry_run,
            library=library,
            skip_completed=not force,
            manifest=manifest,
            chooser=chooser,
        )
    if exit_code:
        raise typer.Exit(code=exit_code)


@app.command()
def status(
    ctx: typer.Context,
    status_filter: Annotated[
        str,
        typer.Option(
            "--status",
            help="Filter by status: all, completed, unavailable or failed.",
        ),
    ] = "all",
    limit: Annotated[
        int,
        typer.Option("--limit", min=1, max=1000, help="Maximum rows to show."),
    ] = 50,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Show what flacdl has downloaded, missed or failed so far."""
    state = _state(ctx)
    config = _load_config(state)
    wanted = _status_filter(status_filter)

    with _open_library(config) as library:
        counts = library.counts()
        records = library.records(wanted, limit=limit)

    if as_json:
        typer.echo(
            json.dumps(
                {
                    "database": str(config.database.path),
                    "counts": {key.value: value for key, value in counts.items() if value},
                    "tracks": [
                        {
                            "title": record.title,
                            "artists": list(record.artists),
                            "album": record.album,
                            "status": record.status.value,
                            "attempts": record.attempts,
                            "confidence": record.confidence,
                            "torrent": record.torrent_name,
                            "source": record.torrent_source,
                            "output_path": str(record.output_path) if record.output_path else None,
                            "message": record.message,
                            "updated_at": record.updated_at,
                        }
                        for record in records
                    ],
                },
                indent=2,
            )
        )
        return

    if not records:
        console.print(
            "[dim]no tracks recorded yet — run [bold]flacdl run[/] first[/]"
            if not any(counts.values())
            else "[dim]no tracks match that status[/]"
        )
        return

    table = Table(box=None, show_edge=False, pad_edge=False, header_style="bold")
    table.add_column("Track")
    table.add_column("Status")
    table.add_column("Conf", justify="right")
    table.add_column("Tries", justify="right")
    table.add_column("Updated")
    table.add_column("Output / reason")
    for record in records:
        label, colour = _STATUS_STYLES.get(record.status, (record.status.value, "white"))
        detail = str(record.output_path) if record.output_path else record.message
        table.add_row(
            escape(f"{'; '.join(record.artists) or 'Unknown Artist'} - {record.title}"),
            f"[{colour}]{label}[/]",
            f"{record.confidence:.1f}" if record.confidence else "",
            str(record.attempts),
            record.updated_at[:16].replace("T", " "),
            escape(detail),
        )
    console.print(table)
    total = sum(counts.values())
    console.print(
        f"[green]{counts[TrackStatus.COMPLETED]}[/] downloaded · "
        f"[yellow]{counts[TrackStatus.UNAVAILABLE]}[/] unavailable · "
        f"[red]{counts[TrackStatus.FAILED]}[/] failed · "
        f"[dim]{total} tracked in {escape(str(config.database.path))}[/]"
    )


def _status_filter(value: str) -> tuple[TrackStatus, ...] | None:
    cleaned = value.strip().lower()
    if cleaned in ("all", "*", ""):
        return None
    aliases = {
        "completed": TrackStatus.COMPLETED,
        "downloaded": TrackStatus.COMPLETED,
        "unavailable": TrackStatus.UNAVAILABLE,
        "failed": TrackStatus.FAILED,
        "skipped": TrackStatus.SKIPPED,
        "matched": TrackStatus.MATCHED,
    }
    try:
        return (aliases[cleaned],)
    except KeyError:
        raise typer.BadParameter(
            "unknown status; use all, completed, unavailable or failed"
        ) from None


@app.command()
def retry(
    ctx: typer.Context,
    status_filter: Annotated[
        str,
        typer.Option(
            "--status",
            help="Which tracks to retry: all, unavailable or failed.",
        ),
    ] = "all",
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Re-run the search without downloading."),
    ] = False,
    manifest: Annotated[
        Path | None,
        typer.Option(
            "--manifest",
            help="Write a run report (.json, .jsonl or .csv).",
            show_default=False,
        ),
    ] = None,
    interactive: Annotated[
        bool,
        typer.Option(
            "--interactive", "-i", help="Ask when several candidates score almost the same."
        ),
    ] = False,
) -> None:
    """Retry tracks that were previously unavailable or failed."""
    state = _state(ctx)
    config = _load_config(state)
    requested = status_filter.strip().lower()

    with _open_library(config) as library:
        if requested in ("all", "*", ""):
            statuses = RETRYABLE_STATUSES
        elif requested == "unavailable":
            statuses = (TrackStatus.UNAVAILABLE,)
        elif requested == "failed":
            statuses = (TrackStatus.FAILED,)
        else:
            raise typer.BadParameter("unknown status; use all, unavailable or failed")
        tracks = library.retryable_tracks(statuses)

        if not tracks:
            console.print(
                "[green]nothing to retry[/] — no unavailable or failed tracks in the library"
            )
            return

        console.print(
            f"[dim]retrying {len(tracks)} track(s) from {escape(str(config.database.path))}[/]"
        )
        exit_code = _execute(
            config,
            tracks,
            dry_run=dry_run,
            library=library,
            skip_completed=True,
            manifest=manifest,
            chooser=_make_chooser(config, interactive=interactive),
        )
    if exit_code:
        raise typer.Exit(code=exit_code)


@app.command()
def verify(
    paths: Annotated[
        list[Path],
        typer.Argument(help="Audio files or directories to check."),
    ],
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON."),
    ] = False,
) -> None:
    """Check that files are real, readable FLAC and report their audio details."""
    files: list[Path] = []
    for path in paths:
        if path.is_dir():
            files.extend(sorted(path.rglob("*.flac")))
        else:
            files.append(path)

    if not files:
        err_console.print("[yellow]nothing to check[/] — no files given")
        raise typer.Exit(code=1)

    results = [verify_file(path) for path in files]

    if as_json:
        typer.echo(
            json.dumps(
                [
                    {
                        "path": str(result.path),
                        "ok": result.ok,
                        "format": result.info.format if result.info else None,
                        "duration_seconds": result.info.duration_seconds if result.info else None,
                        "sample_rate": result.info.sample_rate if result.info else None,
                        "bits_per_sample": result.info.bits_per_sample if result.info else None,
                        "channels": result.info.channels if result.info else None,
                        "title": result.info.title if result.info else None,
                        "artist": result.info.artist if result.info else None,
                        "album": result.info.album if result.info else None,
                        "issues": list(result.issues),
                        "warnings": list(result.warnings),
                    }
                    for result in results
                ],
                indent=2,
            )
        )
    else:
        table = Table(box=None, show_edge=False, pad_edge=False, header_style="bold")
        table.add_column("File")
        table.add_column("Audio")
        table.add_column("Tags")
        table.add_column("Status")
        for result in results:
            info = result.info
            tags = ""
            if info is not None and (info.artist or info.title):
                tags = escape(f"{info.artist or '?'} - {info.title or '?'}")
            if not result.ok:
                status = f"[red]not usable[/] {escape('; '.join(result.issues))}"
            elif result.warnings:
                status = f"[yellow]flagged[/] {escape('; '.join(result.warnings))}"
            else:
                status = "[green]ok[/]"
            table.add_row(
                escape(str(result.path)),
                escape(info.label if info is not None else "—"),
                tags,
                status,
            )
        console.print(table)
        usable = sum(1 for result in results if result.ok)
        flagged = sum(1 for result in results if result.ok and result.warnings)
        console.print(
            f"[green]{usable}[/] usable ({flagged} flagged), "
            f"[red]{len(results) - usable}[/] not usable "
            f"[dim](of {len(results)} file(s))[/]"
        )

    if any(not result.ok for result in results):
        raise typer.Exit(code=1)

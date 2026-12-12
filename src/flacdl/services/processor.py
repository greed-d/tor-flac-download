"""Processing pipeline: playlist → search → download → output path.

`Processor` is the only place that knows the whole flow. It is written as a
generator so the CLI can render progress per track, and every track is isolated:
a failure for one track is recorded and the playlist continues. The single
exception is a *provider-wide* outage (1337x blocked/unreachable), which aborts the
run instead of repeating the same error for every remaining track.
"""

from __future__ import annotations

import logging
import shutil
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from flacdl.database import Library
from flacdl.errors import DatabaseError, DownloadError, SearchError, SearchUnavailableError
from flacdl.metadata.audio import verify_file
from flacdl.metadata.duplicates import OutputIndex
from flacdl.models import Track, TrackStatus
from flacdl.naming import prune_empty_dirs, render_output_path, unique_path
from flacdl.search.engine import SearchEngine
from flacdl.search.matcher import MatchDecision, ScoredTorrent
from flacdl.torrent.manager import DownloadOutcome, DownloadProgress, TorrentDownloader

__all__ = ["Processor", "RunSummary", "TrackOutcome"]

logger = logging.getLogger("flacdl.services.processor")

TrackStarted = Callable[[Track, int], None]
DecisionListener = Callable[[MatchDecision], None]
ProgressListener = Callable[[DownloadProgress], None]
#: Called when the automatic choice is close; return the candidate to use, or
#: ``None`` to skip the track.
CandidateChooser = Callable[[Track, Sequence[ScoredTorrent]], ScoredTorrent | None]


@dataclass(frozen=True, slots=True)
class TrackOutcome:
    """What happened to one requested track."""

    track: Track
    status: TrackStatus
    decision: MatchDecision | None = None
    download: DownloadOutcome | None = None
    path: Path | None = None
    message: str = ""
    #: Suspicious-but-usable findings from verification (shown and persisted).
    warning: str = ""
    #: Candidate chosen interactively, when it differs from the automatic best.
    chosen: ScoredTorrent | None = None

    @property
    def ok(self) -> bool:
        return self.status in (TrackStatus.COMPLETED, TrackStatus.MATCHED)

    @property
    def winner(self) -> ScoredTorrent | None:
        """The candidate this outcome is about (interactive pick or automatic best)."""
        if self.chosen is not None:
            return self.chosen
        return self.decision.best if self.decision is not None else None

    @property
    def confidence(self) -> float:
        winner = self.winner
        if winner is not None:
            return winner.score
        return self.decision.confidence if self.decision is not None else 0.0

    @property
    def detail(self) -> str:
        """One line for the results table: where it went, or why it did not."""
        if not self.ok:
            return self.message
        if self.path is not None and self.warning:
            return f"{self.path} — flagged: {self.warning}"
        if self.path is not None:
            return str(self.path)
        return self.message


@dataclass(frozen=True, slots=True)
class RunSummary:
    """Aggregate result of processing a playlist."""

    outcomes: tuple[TrackOutcome, ...]
    elapsed_seconds: float

    def count(self, *statuses: TrackStatus) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status in statuses)

    @property
    def completed(self) -> int:
        return self.count(TrackStatus.COMPLETED)

    @property
    def matched(self) -> int:
        return self.count(TrackStatus.MATCHED)

    @property
    def unavailable(self) -> int:
        return self.count(TrackStatus.UNAVAILABLE)

    @property
    def failed(self) -> int:
        return self.count(TrackStatus.FAILED)

    @property
    def skipped(self) -> int:
        return self.count(TrackStatus.SKIPPED)

    @property
    def summary_line(self) -> str:
        parts = [f"{self.completed} downloaded"]
        if self.matched:
            parts.append(f"{self.matched} matched (dry run)")
        if self.skipped:
            parts.append(f"{self.skipped} already in library")
        parts.append(f"{self.unavailable} unavailable")
        parts.append(f"{self.failed} failed")
        return f"{', '.join(parts)} of {len(self.outcomes)} track(s) in {self.elapsed_seconds:.0f}s"


class Processor:
    """Run the playlist through search and (unless dry running) download."""

    def __init__(
        self,
        engine: SearchEngine,
        *,
        downloader: TorrentDownloader | None = None,
        output_dir: Path | None = None,
        download_root: Path | None = None,
        template: str = "{artist}/{album}/{track_number} - {title}",
        sanitize_names: bool = True,
        max_segment_length: int = 180,
        normalize_filenames: bool = True,
        dry_run: bool = False,
        library: Library | None = None,
        skip_completed: bool = True,
        verify_files: bool = True,
        detect_duplicates: bool = True,
        duration_tolerance_seconds: float = 5.0,
        output_index: OutputIndex | None = None,
        chooser: CandidateChooser | None = None,
        chooser_margin: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._engine = engine
        self._downloader = downloader
        self._output_dir = output_dir
        self._download_root = download_root
        self._template = template
        self._sanitize_names = sanitize_names
        self._max_segment_length = max_segment_length
        self._normalize_filenames = normalize_filenames
        self._dry_run = dry_run
        self._library = library
        self._skip_completed = skip_completed
        self._verify_files = verify_files
        self._detect_duplicates = detect_duplicates
        self._duration_tolerance = duration_tolerance_seconds
        self._output_index = output_index
        self._chooser = chooser
        self._chooser_margin = chooser_margin
        self._clock = clock

    @property
    def dry_run(self) -> bool:
        return self._dry_run or self._downloader is None

    def process(
        self,
        tracks: Iterable[Track],
        *,
        on_track_start: TrackStarted | None = None,
        on_decision: DecisionListener | None = None,
        on_progress: ProgressListener | None = None,
    ) -> Iterator[TrackOutcome]:
        """Yield one :class:`TrackOutcome` per track, in playlist order."""
        for index, track in enumerate(tracks):
            if on_track_start is not None:
                on_track_start(track, index)
            if (
                self._library is not None
                and self._skip_completed
                and self._library.is_completed(track)
            ):
                logger.info("skipping %s: already in the library", track.label)
                yield TrackOutcome(
                    track, TrackStatus.SKIPPED, message="already downloaded (in library)"
                )
                continue

            existing = self._find_on_disk(track)
            if existing is not None:
                logger.info("skipping %s: already on disk at %s", track.label, existing)
                outcome = TrackOutcome(
                    track,
                    TrackStatus.SKIPPED,
                    path=existing,
                    message="already present in the output directory",
                )
                self._remember(outcome, status=TrackStatus.COMPLETED)
                yield outcome
                continue

            outcome = self.process_track(track, on_decision=on_decision, on_progress=on_progress)
            self._remember(outcome)
            yield outcome

    def _find_on_disk(self, track: Track) -> Path | None:
        """Whether the track is already in the output directory.

        ``--force`` (``skip_completed=False``) means "download it again", so it
        disables this check along with the library check.
        """
        if not self._detect_duplicates or not self._skip_completed or self._output_dir is None:
            return None
        if self._output_index is None:
            self._output_index = OutputIndex(self._output_dir)
        return self._output_index.find(track, tolerance=self._duration_tolerance)

    def _remember(self, outcome: TrackOutcome, *, status: TrackStatus | None = None) -> None:
        """Persist a settled outcome so runs resume and retries are possible."""
        if self._library is None or self.dry_run:
            return
        resolved = status if status is not None else outcome.status
        if resolved in (TrackStatus.SKIPPED, TrackStatus.MATCHED):
            return
        winner = outcome.winner
        try:
            self._library.record(
                outcome.track,
                status=resolved,
                torrent_name=winner.result.name if winner is not None else None,
                torrent_id=winner.result.torrent_id if winner is not None else None,
                torrent_source=winner.result.source if winner is not None else None,
                confidence=outcome.confidence or None,
                output_path=outcome.path,
                message="; ".join(part for part in (outcome.message, outcome.warning) if part),
            )
        except DatabaseError as exc:
            # Losing the history must not lose the downloaded file.
            logger.error("could not record %s in the library: %s", outcome.track.label, exc)

    def process_track(
        self,
        track: Track,
        *,
        on_decision: DecisionListener | None = None,
        on_progress: ProgressListener | None = None,
    ) -> TrackOutcome:
        """Search and download a single track, converting errors into outcomes."""
        logger.info("processing %s", track.label)
        try:
            decision = self._engine.search_track(track)
        except SearchUnavailableError:
            raise
        except SearchError as exc:
            logger.error("search failed for %s: %s", track.label, exc)
            return TrackOutcome(track, TrackStatus.FAILED, message=f"search failed: {exc}")

        if on_decision is not None:
            on_decision(decision)

        if not decision.accepted or decision.best is None:
            logger.info("no acceptable release for %s: %s", track.label, decision.reason)
            return TrackOutcome(track, TrackStatus.UNAVAILABLE, decision, message=decision.reason)

        chosen: ScoredTorrent | None = None
        if self._chooser is not None and decision.ambiguous(self._chooser_margin):
            logger.info("several candidates are close for %s; asking", track.label)
            chosen = self._chooser(track, decision.candidates)
            if chosen is None:
                return TrackOutcome(
                    track,
                    TrackStatus.SKIPPED,
                    decision,
                    message="skipped during interactive selection",
                )

        if self.dry_run:
            return TrackOutcome(
                track,
                TrackStatus.MATCHED,
                decision,
                chosen=chosen,
                message="dry run: not downloaded",
            )

        outcome = self._download(track, decision, on_progress=on_progress, chosen=chosen)
        if isinstance(outcome, TrackOutcome):
            return outcome

        try:
            path = self._place(outcome)
        except (OSError, DownloadError) as exc:
            logger.error("cannot place %s: %s", track.label, exc)
            return TrackOutcome(
                track,
                TrackStatus.FAILED,
                decision,
                download=outcome,
                chosen=chosen,
                message=f"downloaded but could not be filed: {exc}",
            )

        message = f"downloaded in {outcome.elapsed_seconds:.0f}s"
        warning = ""
        verification = (
            verify_file(path, track=track, tolerance=self._duration_tolerance)
            if self._verify_files
            else None
        )
        if verification is not None:
            for finding in verification.warnings:
                logger.warning("%s: %s", path, finding)
            if not verification.ok:
                logger.error("verification failed for %s: %s", path, "; ".join(verification.issues))
                return TrackOutcome(
                    track,
                    TrackStatus.FAILED,
                    decision,
                    download=outcome,
                    path=path,
                    chosen=chosen,
                    message=f"verification failed: {'; '.join(verification.issues)}",
                )
            message = f"{message} · {verification.summary}"
            warning = "; ".join(verification.warnings)

        return TrackOutcome(
            track,
            TrackStatus.COMPLETED,
            decision,
            download=outcome,
            path=path,
            chosen=chosen,
            message=message,
            warning=warning,
        )

    # -- internals --------------------------------------------------------------------
    def _download(
        self,
        track: Track,
        decision: MatchDecision,
        *,
        on_progress: ProgressListener | None,
        chosen: ScoredTorrent | None = None,
    ) -> DownloadOutcome | TrackOutcome:
        selected = chosen or decision.best
        assert selected is not None  # guarded by the caller
        try:
            magnet = self._engine.provider.resolve_magnet(selected.result)
        except SearchError as exc:
            logger.error("cannot resolve magnet for %s: %s", track.label, exc)
            return TrackOutcome(
                track,
                TrackStatus.FAILED,
                decision,
                chosen=chosen,
                message=f"magnet lookup failed: {exc}",
            )

        assert self._downloader is not None  # guarded by dry_run
        try:
            return self._downloader.download(track, magnet, progress=on_progress)
        except DownloadError as exc:
            logger.error("download failed for %s: %s", track.label, exc)
            return TrackOutcome(
                track,
                TrackStatus.FAILED,
                decision,
                chosen=chosen,
                message=f"download failed: {exc}",
            )

    def _place(self, outcome: DownloadOutcome) -> Path:
        """Move the downloaded file from scratch space into the output directory."""
        if self._output_dir is None:
            return outcome.path

        if self._normalize_filenames:
            relative = render_output_path(
                outcome.track,
                outcome.path,
                template=self._template,
                sanitize=self._sanitize_names,
                max_segment_length=self._max_segment_length,
            )
        else:
            relative = Path(outcome.path.name)

        destination = unique_path(self._output_dir / relative)
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(outcome.path), str(destination))
        except OSError as exc:
            raise DownloadError(f"cannot move {outcome.path} to {destination}: {exc}") from exc

        if self._download_root is not None:
            prune_empty_dirs(outcome.path.parent, stop=self._download_root)
        logger.info("filed %s as %s", outcome.track.label, destination)
        return destination

    @staticmethod
    def summarise(outcomes: Iterable[TrackOutcome], *, elapsed_seconds: float) -> RunSummary:
        return RunSummary(tuple(outcomes), round(elapsed_seconds, 1))

"""Tests for the processing pipeline (search → download → file placement)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from conftest import (
    FakeBackend,
    FakeClock,
    FakeSearchProvider,
    make_flac_bytes,
    make_status,
    write_flac,
)
from flacdl.config import DownloadConfig, MatchingConfig, SearchConfig
from flacdl.database import Library
from flacdl.errors import DatabaseError, DownloadError, SearchError, SearchUnavailableError
from flacdl.models import TorrentResult, Track, TrackStatus
from flacdl.search.engine import SearchEngine
from flacdl.search.matcher import ScoredTorrent
from flacdl.services import Processor, TrackOutcome
from flacdl.torrent.base import DownloadStatus, TorrentFile, TorrentState
from flacdl.torrent.manager import TorrentDownloader

TRACK = Track(
    title="Halo",
    artists=("Beyoncé",),
    album="I Am... Sasha Fierce",
    release_year=2008,
    track_number=3,
)
SINGLE = TorrentResult(name="Beyonce - Halo [FLAC] [Single]", torrent_id="single", seeders=20)
FILES = (TorrentFile(index=2, name="Album/03 - Halo.flac", size=9),)


@dataclass
class FakeDiskUsage:
    free: int


def make_processor(
    tmp_path: Path,
    *,
    responses: dict[str, Sequence[TorrentResult]] | None = None,
    provider: FakeSearchProvider | None = None,
    files: Sequence[TorrentFile] = FILES,
    statuses: Sequence[DownloadStatus] = (),
    dry_run: bool = False,
    normalize_filenames: bool = True,
    detect_duplicates: bool = True,
    template: str = "{artist}/{album}/{track_number} - {title}",
    downloads: DownloadConfig | None = None,
    verify_files: bool = True,
) -> Processor:
    provider = provider or FakeSearchProvider(responses or {})
    engine = SearchEngine(provider, search=SearchConfig(), matching=MatchingConfig())
    scratch = tmp_path / "scratch"
    clock = FakeClock()
    backend = FakeBackend(
        files,
        statuses or [make_status(state=TorrentState.COMPLETED, progress=1.0, save_path=scratch)],
    )
    downloader = TorrentDownloader(
        backend,
        downloads=downloads or DownloadConfig(min_free_space_gb=0.0, poll_interval_seconds=1.0),
        save_path=scratch,
        clock=clock.clock,
        sleep=clock.sleep,
        disk_usage=lambda path: FakeDiskUsage(free=10**12),
    )
    return Processor(
        engine,
        downloader=None if dry_run else downloader,
        output_dir=tmp_path / "out",
        download_root=scratch,
        template=template,
        normalize_filenames=normalize_filenames,
        detect_duplicates=detect_duplicates,
        verify_files=verify_files,
        dry_run=dry_run,
    )


def create_download(scratch: Path, name: str = "Album/03 - Halo.flac") -> Path:
    """Put a real (synthetic) FLAC where the fake backend pretends to download it."""
    return write_flac(scratch / name)


def test_dry_run_matches_without_downloading(tmp_path: Path) -> None:
    processor = make_processor(tmp_path, responses={"Beyoncé Halo": [SINGLE]}, dry_run=True)

    (outcome,) = list(processor.process([TRACK]))

    assert outcome.status is TrackStatus.MATCHED
    assert outcome.ok
    assert outcome.decision is not None and outcome.decision.best is not None
    assert outcome.path is None
    assert "dry run" in outcome.message
    assert not (tmp_path / "out").exists()


def test_successful_download_is_filed_by_template(tmp_path: Path) -> None:
    create_download(tmp_path / "scratch")
    processor = make_processor(tmp_path, responses={"Beyoncé Halo": [SINGLE]})

    (outcome,) = list(processor.process([TRACK]))

    assert outcome.status is TrackStatus.COMPLETED
    expected = tmp_path / "out" / "Beyoncé" / "I Am... Sasha Fierce" / "03 - Halo.flac"
    assert outcome.path == expected
    assert expected.read_bytes() == make_flac_bytes()
    # Scratch space was cleaned up, not left behind as empty album folders.
    assert not (tmp_path / "scratch" / "Album").exists()


def test_unavailable_track_is_reported(tmp_path: Path) -> None:
    processor = make_processor(tmp_path)

    (outcome,) = list(processor.process([TRACK]))

    assert outcome.status is TrackStatus.UNAVAILABLE
    assert not outcome.ok
    assert outcome.message == "no search results"


def test_download_failure_is_isolated(tmp_path: Path) -> None:
    other = Track(title="Happy", artists=("Pharrell Williams",), track_number=1)
    processor = make_processor(
        tmp_path,
        responses={
            "Beyoncé Halo": [TorrentResult(name="Beyonce - Halo [FLAC]", torrent_id="x", seeders=9)]
        },
        files=(TorrentFile(index=0, name="Album/01 - Something Else.flac", size=9),),
    )

    outcomes = list(processor.process([TRACK, other]))

    assert outcomes[0].status is TrackStatus.FAILED
    assert "look like" in outcomes[0].message
    assert outcomes[1].status is TrackStatus.UNAVAILABLE


def test_magnet_lookup_failure_is_reported(tmp_path: Path) -> None:
    class BrokenMagnetProvider(FakeSearchProvider):
        def resolve_magnet(self, result: TorrentResult) -> str:
            raise SearchError("no magnet")

    processor = make_processor(
        tmp_path,
        provider=BrokenMagnetProvider({"Beyoncé Halo": [SINGLE]}),
    )

    (outcome,) = list(processor.process([TRACK]))

    assert outcome.status is TrackStatus.FAILED
    assert "magnet lookup failed" in outcome.message


def test_per_track_search_error_does_not_stop_the_playlist(tmp_path: Path) -> None:
    create_download(tmp_path / "scratch")
    other = Track(title="Happy", artists=("Pharrell Williams",), track_number=1)

    class FlakyProvider(FakeSearchProvider):
        def search(self, query: str, *, limit: int) -> Sequence[TorrentResult]:
            if "Halo" in query:
                raise SearchError("one-off failure")
            return [SINGLE]

    processor = make_processor(tmp_path, provider=FlakyProvider(), files=FILES)

    outcomes = list(processor.process([TRACK, other]))

    assert len(outcomes) == 2  # the playlist continued past the failing track
    assert outcomes[0].status is TrackStatus.FAILED
    assert "search failed" in outcomes[0].message
    # The second track was still searched; the fake provider only knows Halo, so it
    # ends up unavailable rather than crashing the run.
    assert outcomes[1].status is TrackStatus.UNAVAILABLE


def test_provider_wide_failure_aborts_the_run(tmp_path: Path) -> None:
    processor = make_processor(
        tmp_path, provider=FakeSearchProvider(fail_with=SearchUnavailableError("blocked"))
    )

    with pytest.raises(SearchUnavailableError):
        list(processor.process([TRACK]))


def test_existing_output_file_is_not_overwritten(tmp_path: Path) -> None:
    create_download(tmp_path / "scratch")
    existing = tmp_path / "out" / "Beyoncé" / "I Am... Sasha Fierce" / "03 - Halo.flac"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"original")

    processor = make_processor(tmp_path, responses={"Beyoncé Halo": [SINGLE]})
    (outcome,) = list(processor.process([TRACK]))

    assert existing.read_bytes() == b"original"
    assert outcome.path == existing.with_name("03 - Halo (1).flac")
    assert outcome.path is not None and outcome.path.read_bytes() == make_flac_bytes()


def test_original_filename_can_be_preserved(tmp_path: Path) -> None:
    create_download(tmp_path / "scratch")
    processor = make_processor(
        tmp_path,
        responses={"Beyoncé Halo": [SINGLE]},
        normalize_filenames=False,
    )

    (outcome,) = list(processor.process([TRACK]))

    assert outcome.path == tmp_path / "out" / "03 - Halo.flac"


def test_progress_and_decision_callbacks_fire(tmp_path: Path) -> None:
    create_download(tmp_path / "scratch")
    processor = make_processor(tmp_path, responses={"Beyoncé Halo": [SINGLE]})
    events: list[str] = []

    list(
        processor.process(
            [TRACK],
            on_track_start=lambda track, index: events.append(f"start:{index}"),
            on_decision=lambda decision: events.append(f"decision:{decision.accepted}"),
            on_progress=lambda progress: events.append(f"progress:{progress.percent}"),
        )
    )

    assert events[0] == "start:0"
    assert events[1] == "decision:True"
    assert any(event.startswith("progress:") for event in events)


def test_summary_counts() -> None:
    outcomes = (
        TrackOutcome(TRACK, TrackStatus.COMPLETED, path=Path("/x")),
        TrackOutcome(TRACK, TrackStatus.UNAVAILABLE),
        TrackOutcome(TRACK, TrackStatus.FAILED),
        TrackOutcome(TRACK, TrackStatus.MATCHED),
    )

    summary = Processor.summarise(outcomes, elapsed_seconds=12.34)

    assert summary.completed == 1
    assert summary.unavailable == 1
    assert summary.failed == 1
    assert summary.matched == 1
    assert "1 downloaded" in summary.summary_line
    assert "12s" in summary.summary_line


def test_download_backend_errors_become_failed_outcomes(tmp_path: Path) -> None:
    class FailingBackend(FakeBackend):
        def add_magnet(self, magnet: str, *, save_path: Path, paused: bool = True) -> str:
            raise DownloadError("qBittorrent went away")

    create_download(tmp_path / "scratch")
    provider = FakeSearchProvider({"Beyoncé Halo": [SINGLE]})
    engine = SearchEngine(provider, search=SearchConfig(), matching=MatchingConfig())
    downloader = TorrentDownloader(
        FailingBackend(),
        downloads=DownloadConfig(min_free_space_gb=0.0),
        save_path=tmp_path / "scratch",
        sleep=lambda seconds: None,
        disk_usage=lambda path: FakeDiskUsage(free=10**12),
    )
    processor = Processor(engine, downloader=downloader, output_dir=tmp_path / "out")

    (outcome,) = list(processor.process([TRACK]))

    assert outcome.status is TrackStatus.FAILED
    assert "qBittorrent went away" in outcome.message


# --------------------------------------------------------------------------------------
# Library integration (Milestone 5)
# --------------------------------------------------------------------------------------
def make_library_processor(
    tmp_path: Path,
    library: Library,
    *,
    responses: dict[str, Sequence[TorrentResult]] | None = None,
    skip_completed: bool = True,
    dry_run: bool = False,
) -> Processor:
    create_download(tmp_path / "scratch")
    provider = FakeSearchProvider(
        responses if responses is not None else {"Beyoncé Halo": [SINGLE]}
    )
    engine = SearchEngine(provider, search=SearchConfig(), matching=MatchingConfig())
    if dry_run:
        downloader = None
    else:
        downloader = TorrentDownloader(
            FakeBackend(
                FILES,
                [
                    make_status(
                        state=TorrentState.COMPLETED, progress=1.0, save_path=tmp_path / "scratch"
                    )
                ],
            ),
            downloads=DownloadConfig(min_free_space_gb=0.0, poll_interval_seconds=1.0),
            save_path=tmp_path / "scratch",
            sleep=lambda seconds: None,
            disk_usage=lambda path: FakeDiskUsage(free=10**12),
        )
    return Processor(
        engine,
        downloader=downloader,
        output_dir=tmp_path / "out",
        library=library,
        skip_completed=skip_completed,
        dry_run=dry_run,
    )


def test_completed_tracks_are_skipped(tmp_path: Path) -> None:
    with Library(tmp_path / "library.db") as library:
        first = make_library_processor(tmp_path, library)
        (outcome,) = list(first.process([TRACK]))
        assert outcome.status is TrackStatus.COMPLETED

        second = make_library_processor(tmp_path, library)
        (again,) = list(second.process([TRACK]))

    assert again.status is TrackStatus.SKIPPED
    assert "already" in again.message


def test_skip_completed_can_be_disabled(tmp_path: Path) -> None:
    with Library(tmp_path / "library.db") as library:
        list(make_library_processor(tmp_path, library).process([TRACK]))
        forced = make_library_processor(tmp_path, library, skip_completed=False)
        (outcome,) = list(forced.process([TRACK]))

    assert outcome.status is TrackStatus.COMPLETED


def test_outcomes_are_recorded(tmp_path: Path) -> None:
    with Library(tmp_path / "library.db") as library:
        make_library_processor(tmp_path, library).process([TRACK]).__next__()
        record = library.get(TRACK)

    assert record is not None
    assert record.status is TrackStatus.COMPLETED
    assert record.torrent_id == SINGLE.torrent_id
    assert record.torrent_source == SINGLE.source
    assert record.confidence is not None and record.confidence > 0
    assert record.output_path is not None


def test_unavailable_outcomes_are_recorded_for_retry(tmp_path: Path) -> None:
    with Library(tmp_path / "library.db") as library:
        processor = make_library_processor(tmp_path, library, responses={})
        (outcome,) = list(processor.process([TRACK]))
        record = library.get(TRACK)

    assert outcome.status is TrackStatus.UNAVAILABLE
    assert record is not None and record.status is TrackStatus.UNAVAILABLE
    assert record.message == "no search results"


def test_dry_runs_do_not_touch_the_library(tmp_path: Path) -> None:
    with Library(tmp_path / "library.db") as library:
        processor = make_library_processor(tmp_path, library, dry_run=True)
        (outcome,) = list(processor.process([TRACK]))
        record = library.get(TRACK)

    assert outcome.status is TrackStatus.MATCHED
    assert record is None


# --------------------------------------------------------------------------------------
# Verification and duplicate detection (Milestone 6)
# --------------------------------------------------------------------------------------
def test_invalid_download_fails_verification(tmp_path: Path) -> None:
    broken = tmp_path / "scratch" / "Album/03 - Halo.flac"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_bytes(b"this is not audio")
    processor = make_processor(tmp_path, responses={"Beyoncé Halo": [SINGLE]})

    (outcome,) = list(processor.process([TRACK]))

    assert outcome.status is TrackStatus.FAILED
    assert "verification failed" in outcome.message
    assert outcome.path == tmp_path / "out" / "Beyoncé" / "I Am... Sasha Fierce" / "03 - Halo.flac"


def test_duration_mismatch_is_flagged_but_kept(tmp_path: Path) -> None:
    track = Track(
        title="Halo",
        artists=("Beyoncé",),
        album="I Am... Sasha Fierce",
        track_number=3,
        duration_seconds=261.0,
    )
    create_download(tmp_path / "scratch")  # a 3 s file
    processor = make_processor(tmp_path, responses={"Beyoncé Halo": [SINGLE]})

    (outcome,) = list(processor.process([track]))

    assert outcome.status is TrackStatus.COMPLETED
    assert "duration differs" in outcome.warning
    assert "flagged" in outcome.detail


def test_verified_download_reports_audio_details(tmp_path: Path) -> None:
    create_download(tmp_path / "scratch")
    processor = make_processor(tmp_path, responses={"Beyoncé Halo": [SINGLE]})

    (outcome,) = list(processor.process([TRACK]))

    assert "FLAC" in outcome.message


def test_verification_can_be_disabled(tmp_path: Path) -> None:
    broken = tmp_path / "scratch" / "Album/03 - Halo.flac"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_bytes(b"not audio")
    processor = make_processor(tmp_path, responses={"Beyoncé Halo": [SINGLE]}, verify_files=False)

    (outcome,) = list(processor.process([TRACK]))

    assert outcome.status is TrackStatus.COMPLETED


def test_track_already_on_disk_is_skipped(tmp_path: Path) -> None:
    existing = tmp_path / "out" / "Beyoncé" / "I Am... Sasha Fierce" / "03 - Halo.flac"
    write_flac(existing)

    with Library(tmp_path / "library.db") as library:
        processor = make_library_processor(tmp_path, library)
        (outcome,) = list(processor.process([TRACK]))
        recorded = library.is_completed(TRACK)

    assert outcome.status is TrackStatus.SKIPPED
    assert outcome.path == existing
    assert "output directory" in outcome.message
    assert recorded  # so later runs skip from the database too


def test_duplicate_detection_can_be_disabled(tmp_path: Path) -> None:
    existing = tmp_path / "out" / "Beyoncé" / "I Am... Sasha Fierce" / "03 - Halo.flac"
    write_flac(existing)
    create_download(tmp_path / "scratch")
    processor = make_processor(
        tmp_path, responses={"Beyoncé Halo": [SINGLE]}, detect_duplicates=False
    )

    (outcome,) = list(processor.process([TRACK]))

    assert outcome.status is TrackStatus.COMPLETED


# --------------------------------------------------------------------------------------
# Interactive selection (Milestone 7)
# --------------------------------------------------------------------------------------
ALBUM = TorrentResult(
    name="Beyonce - I Am... Sasha Fierce (2008) [FLAC]",
    torrent_id="album",
    seeders=50,
)


def test_interactive_choice_overrides_the_automatic_pick(tmp_path: Path) -> None:
    create_download(tmp_path / "scratch")
    provider = FakeSearchProvider({"Beyoncé Halo": [SINGLE, ALBUM]})
    engine = SearchEngine(provider, search=SearchConfig(), matching=MatchingConfig())

    def choose(track: Track, candidates: Sequence[ScoredTorrent]) -> ScoredTorrent | None:
        return next(c for c in candidates if c.result.torrent_id == "album")

    downloader = TorrentDownloader(
        FakeBackend(
            FILES,
            [
                make_status(
                    state=TorrentState.COMPLETED, progress=1.0, save_path=tmp_path / "scratch"
                )
            ],
        ),
        downloads=DownloadConfig(min_free_space_gb=0.0, poll_interval_seconds=1.0),
        save_path=tmp_path / "scratch",
        sleep=lambda seconds: None,
        disk_usage=lambda path: FakeDiskUsage(free=10**12),
    )
    processor = Processor(
        engine,
        downloader=downloader,
        output_dir=tmp_path / "out",
        chooser=choose,
        chooser_margin=10.0,
    )

    (outcome,) = list(processor.process([TRACK]))

    assert provider.resolved == ["album"]
    assert outcome.winner is not None and outcome.winner.result.torrent_id == "album"
    assert outcome.status is TrackStatus.COMPLETED


def test_interactive_choice_can_skip_a_track(tmp_path: Path) -> None:
    create_download(tmp_path / "scratch")
    processor = make_processor(tmp_path, responses={"Beyoncé Halo": [SINGLE, ALBUM]})
    object.__setattr__(processor, "_chooser", lambda track, candidates: None)
    object.__setattr__(processor, "_chooser_margin", 100.0)

    (outcome,) = list(processor.process([TRACK]))

    assert outcome.status is TrackStatus.SKIPPED
    assert "interactive" in outcome.message


def test_chooser_is_not_asked_for_a_clear_winner(tmp_path: Path) -> None:
    create_download(tmp_path / "scratch")
    asked: list[object] = []

    def choose(  # pragma: no cover - must not be called
        track: Track, candidates: Sequence[ScoredTorrent]
    ) -> ScoredTorrent | None:
        asked.append(track)
        return candidates[0]

    processor = make_processor(tmp_path, responses={"Beyoncé Halo": [SINGLE]})
    object.__setattr__(processor, "_chooser", choose)

    (outcome,) = list(processor.process([TRACK]))

    assert outcome.status is TrackStatus.COMPLETED
    assert asked == []


def test_placement_failure_is_reported(tmp_path: Path) -> None:
    create_download(tmp_path / "scratch")
    blocked = tmp_path / "out"
    blocked.write_text("this is a file, not a directory", encoding="utf-8")
    processor = make_processor(tmp_path, responses={"Beyoncé Halo": [SINGLE]})
    object.__setattr__(processor, "_output_dir", blocked)

    (outcome,) = list(processor.process([TRACK]))

    assert outcome.status is TrackStatus.FAILED
    assert "could not be filed" in outcome.message


def test_library_write_failure_does_not_lose_the_download(tmp_path: Path) -> None:
    class BrokenLibrary:
        def is_completed(self, track: Track) -> bool:
            return False

        def record(self, *args: object, **kwargs: object) -> None:
            raise DatabaseError("disk full")

    create_download(tmp_path / "scratch")
    processor = make_processor(tmp_path, responses={"Beyoncé Halo": [SINGLE]})
    object.__setattr__(processor, "_library", BrokenLibrary())

    (outcome,) = list(processor.process([TRACK]))

    assert outcome.status is TrackStatus.COMPLETED
    assert outcome.path is not None and outcome.path.is_file()

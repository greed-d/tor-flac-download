"""Torrent scoring and selection.

The matcher is deliberately pure: it takes a requested :class:`~flacdl.models.Track`
and a list of :class:`~flacdl.models.TorrentResult` objects and returns a ranked,
explained decision. No network, no configuration files, no I/O — which makes the
"don't download the wrong release" rules cheap to test.

Two kinds of rules are combined:

* **Hard gates** (:func:`_rejection_reason`) — objective reasons a candidate must
  never be downloaded: wrong artist, karaoke/tribute versions, lossy audio when
  FLAC is required, too few seeders, albums when album downloads are disabled.
* **Soft scoring** — a weighted 0-100 confidence built from title/artist/album
  similarity, audio format, release year, seeders and evidence the release
  actually contains the track. The caller's ``min_match_score`` threshold decides
  whether the best remaining candidate is good enough.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from enum import StrEnum

from flacdl.models import TorrentResult, Track, normalize_text

__all__ = [
    "DEFAULT_WEIGHTS",
    "AudioFormat",
    "MatchDecision",
    "MatchOptions",
    "ReleaseKind",
    "ScoreBreakdown",
    "ScoredTorrent",
    "contains_phrase",
    "decide",
    "detect_audio_format",
    "extract_years",
    "rank_candidates",
    "score_torrent",
    "similarity",
]

#: Default signal weights. ``flacdl.config.WeightsConfig`` mirrors these values and
#: a test keeps the two in sync.
DEFAULT_WEIGHTS: Mapping[str, float] = {
    "title": 35.0,
    "artist": 25.0,
    "album": 15.0,
    "format": 15.0,
    "year": 5.0,
    "seeders": 5.0,
    "contains_track": 20.0,
}

#: Words that mean the release is *not* the recording the user asked for.
_UNWANTED_VARIANTS: frozenset[str] = frozenset(
    {
        "karaoke",
        "tribute",
        "cover",
        "covers",
        "instrumental",
        "acapella",
        "nightcore",
        "sped",
        "slowed",
        "reverb",
        "8d",
        "made",
        "famous",
    }
)

#: Edition suffixes that Spotify and torrent names disagree about.
_EDITION_WORDS: frozenset[str] = frozenset(
    {
        "deluxe",
        "edition",
        "expanded",
        "remaster",
        "remastered",
        "anniversary",
        "bonus",
        "special",
        "version",
        "explicit",
        "clean",
        "mono",
        "stereo",
        "reissue",
    }
)

_LOSSLESS_TOKENS: frozenset[str] = frozenset(
    {"wav", "ape", "alac", "aiff", "aif", "dsd", "dsf", "lossless", "shn", "wv"}
)
_LOSSY_TOKENS: frozenset[str] = frozenset(
    {"mp3", "aac", "m4a", "ogg", "opus", "wma", "v0", "v2", "192", "256", "320"}
)
_COMPILATION_TOKENS: frozenset[str] = frozenset(
    {"discography", "anthology", "compilation", "collection", "boxset"}
)

_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")

#: Score bonus for single/EP releases when ``prefer_individual_tracks`` is set.
#: Large enough to beat an album release matched through album evidence, small
#: enough that a clearly better album still wins.
INDIVIDUAL_TRACK_BONUS: float = 3.0


class AudioFormat(StrEnum):
    """Audio codec family inferred from a release name."""

    FLAC = "flac"
    OTHER_LOSSLESS = "lossless"
    LOSSY = "lossy"
    UNKNOWN = "unknown"

    @property
    def is_lossless(self) -> bool:
        return self in (AudioFormat.FLAC, AudioFormat.OTHER_LOSSLESS)


class ReleaseKind(StrEnum):
    """Shape of a release, inferred from its name."""

    SINGLE = "single"
    EP = "ep"
    ALBUM = "album"
    COMPILATION = "compilation"
    UNKNOWN = "unknown"

    @property
    def is_album_like(self) -> bool:
        return self in (ReleaseKind.ALBUM, ReleaseKind.COMPILATION)


@dataclass(frozen=True, slots=True)
class ScoreBreakdown:
    """Per-signal scores (0-1) and the weighted total (0-100)."""

    title: float
    artist: float
    album: float
    format: float
    year: float
    seeders: float
    contains_track: float
    total: float


@dataclass(frozen=True, slots=True)
class MatchOptions:
    """Tunables for scoring and gating, independent of the config layer."""

    weights: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    min_match_score: float = 75.0
    min_seeders: int = 2
    prefer_flac: bool = True
    allow_album_downloads: bool = True
    prefer_individual_tracks: bool = True

    def kind_rank(self, kind: ReleaseKind) -> int:
        """Sort order for release kinds when scores tie."""
        if self.prefer_individual_tracks:
            order = (
                ReleaseKind.SINGLE,
                ReleaseKind.EP,
                ReleaseKind.ALBUM,
                ReleaseKind.UNKNOWN,
                ReleaseKind.COMPILATION,
            )
        else:
            order = (
                ReleaseKind.ALBUM,
                ReleaseKind.EP,
                ReleaseKind.SINGLE,
                ReleaseKind.UNKNOWN,
                ReleaseKind.COMPILATION,
            )
        return order.index(kind)


@dataclass(frozen=True, slots=True)
class ScoredTorrent:
    """A scored candidate, with the reason it was rejected (if it was)."""

    result: TorrentResult
    score: float
    breakdown: ScoreBreakdown
    audio_format: AudioFormat
    release_kind: ReleaseKind
    rejected_reason: str | None = None

    @property
    def accepted(self) -> bool:
        return self.rejected_reason is None

    @property
    def format_label(self) -> str:
        return {
            AudioFormat.FLAC: "FLAC",
            AudioFormat.OTHER_LOSSLESS: "lossless",
            AudioFormat.LOSSY: "lossy",
            AudioFormat.UNKNOWN: "unknown format",
        }[self.audio_format]


@dataclass(frozen=True, slots=True)
class MatchDecision:
    """Outcome of matching one track against the available torrents."""

    track: Track
    candidates: tuple[ScoredTorrent, ...] = ()
    best: ScoredTorrent | None = None
    reason: str = ""
    queries: tuple[str, ...] = ()
    #: True when the track could not be searched at all (provider error), as opposed
    #: to a successful search that found no acceptable release.
    error: bool = False

    @property
    def accepted(self) -> bool:
        return self.best is not None

    @property
    def confidence(self) -> float:
        if self.best is not None:
            return self.best.score
        return self.candidates[0].score if self.candidates else 0.0

    def ambiguous(self, margin: float) -> bool:
        """Whether several accepted candidates are too close to choose confidently.

        Used for interactive selection: only ask the user when the decision is
        genuinely close, so an unambiguous run never stops for input.
        """
        if self.best is None:
            return False
        rivals = [
            candidate
            for candidate in self.candidates
            if candidate.accepted
            and candidate is not self.best
            and self.best.score - candidate.score <= margin
        ]
        return bool(rivals)


# --------------------------------------------------------------------------------------
# Text helpers
# --------------------------------------------------------------------------------------
def _tokens(text: str) -> list[str]:
    return normalize_text(text).split()


def _strip_editions(text: str) -> str:
    """Drop edition words so ``Album (Deluxe)`` still matches ``Album``."""
    return " ".join(token for token in _tokens(text) if token not in _EDITION_WORDS)


def contains_phrase(haystack: str, needle: str) -> bool:
    """Whether ``needle`` appears as a contiguous token sequence in ``haystack``."""
    hay = _tokens(haystack)
    pin = _tokens(needle)
    if not pin or len(pin) > len(hay):
        return False
    return any(hay[index : index + len(pin)] == pin for index in range(len(hay) - len(pin) + 1))


def similarity(left: str, right: str) -> float:
    """Similarity in ``[0, 1]`` between two names, tolerant of noise and accents."""
    a, b = normalize_text(left), normalize_text(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = SequenceMatcher(None, a, b, autojunk=False).ratio()
    if contains_phrase(a, b) or contains_phrase(b, a):
        # A name contained in a longer release title is a strong match.
        ratio = max(ratio, 0.9)
    return ratio


def extract_years(name: str) -> tuple[int, ...]:
    """All plausible four-digit years in a release name, in order of appearance."""
    years: list[int] = []
    for match in _YEAR.finditer(name):
        year = int(match.group(1))
        if year not in years:
            years.append(year)
    return tuple(years)


def detect_audio_format(name: str) -> AudioFormat:
    """Infer the audio format from a release name (FLAC wins over other hints)."""
    tokens = set(_tokens(name))
    if "flac" in tokens:
        return AudioFormat.FLAC
    if tokens & _LOSSLESS_TOKENS:
        return AudioFormat.OTHER_LOSSLESS
    if tokens & _LOSSY_TOKENS or any(token.endswith("kbps") for token in tokens):
        return AudioFormat.LOSSY
    return AudioFormat.UNKNOWN


def _year_similarity(year: int | None, years: Sequence[int]) -> float:
    if year is None or not years:
        return 0.5  # no information either way; do not punish
    difference = min(abs(year - candidate) for candidate in years)
    if difference == 0:
        return 1.0
    if difference == 1:
        return 0.75
    if difference == 2:
        return 0.5
    return 0.25


def _seeder_similarity(seeders: int) -> float:
    """Log-scaled popularity: 0 seeders -> 0, 50+ -> 1."""
    return min(1.0, math.log10(1 + max(0, seeders)) / math.log10(51))


def _weighted_total(weights: Mapping[str, float], signals: Mapping[str, float]) -> float:
    total_weight = sum(max(0.0, weights.get(name, 0.0)) for name in signals)
    if total_weight <= 0:
        return 0.0
    weighted = sum(max(0.0, weights.get(name, 0.0)) * value for name, value in signals.items())
    return round(100.0 * weighted / total_weight, 2)


# --------------------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------------------
def _release_kind(name_norm: str, *, album_evidence: bool) -> ReleaseKind:
    tokens = set(name_norm.split())
    if tokens & _COMPILATION_TOKENS:
        return ReleaseKind.COMPILATION
    if "single" in tokens:
        return ReleaseKind.SINGLE
    if "ep" in tokens:
        return ReleaseKind.EP
    if album_evidence:
        return ReleaseKind.ALBUM
    return ReleaseKind.UNKNOWN


def _rejection_reason(
    track: Track,
    result: TorrentResult,
    *,
    options: MatchOptions,
    audio_format: AudioFormat,
    release_kind: ReleaseKind,
    title_score: float,
    artist_score: float,
    name_norm: str,
) -> str | None:
    """Hard gates: objective reasons never to download this candidate."""
    if result.seeders < options.min_seeders:
        return f"only {result.seeders} seeder(s); minimum is {options.min_seeders}"

    if options.prefer_flac and audio_format is AudioFormat.LOSSY:
        return f"lossy format ({audio_format}); FLAC is preferred"

    if track.primary_artist and artist_score < 0.6:
        return f"artist does not match {track.primary_artist!r}"

    if title_score < 0.5:
        return "requested track or album is not in the release name"

    if release_kind.is_album_like and not options.allow_album_downloads:
        return "album downloads are disabled"

    requested = normalize_text(track.title)
    announced = requested + " " + normalize_text(track.album or "")
    unwanted = sorted(token for token in _tokens(name_norm) if token in _UNWANTED_VARIANTS)
    if unwanted and not any(token in _tokens(announced) for token in unwanted):
        return f"looks like an unwanted variant ({', '.join(unwanted)})"

    return None


def score_torrent(
    track: Track,
    result: TorrentResult,
    *,
    options: MatchOptions | None = None,
) -> ScoredTorrent:
    """Score one torrent listing against one requested track."""
    opts = options or MatchOptions()
    name_norm = normalize_text(result.name)

    title_norm = _strip_editions(track.title)
    artist_norm = normalize_text(track.primary_artist)
    album_norm = _strip_editions(track.album) if track.album else ""

    album_evidence = bool(album_norm) and contains_phrase(name_norm, album_norm)
    title_in_name = contains_phrase(name_norm, title_norm)

    title_score = similarity(title_norm, name_norm)
    if title_in_name:
        title_score = max(title_score, 0.95)
    if album_evidence:
        # Album torrents never repeat the track name; a matching album is evidence
        # that the requested track is inside, so it must not be penalised here.
        title_score = max(title_score, 0.8)

    artist_score = similarity(artist_norm, name_norm) if artist_norm else 0.5
    album_score = similarity(album_norm, name_norm) if album_norm else 0.5

    audio_format = detect_audio_format(result.name)
    format_score = {
        AudioFormat.FLAC: 1.0,
        AudioFormat.OTHER_LOSSLESS: 0.8,
        AudioFormat.LOSSY: 0.2,
        AudioFormat.UNKNOWN: 0.3,
    }[audio_format]

    year_score = _year_similarity(track.release_year, extract_years(result.name))
    seeder_score = _seeder_similarity(result.seeders)
    contains_track = 1.0 if title_in_name else (0.6 if album_evidence else 0.0)
    release_kind = _release_kind(name_norm, album_evidence=album_evidence)

    total = _weighted_total(
        opts.weights,
        {
            "title": title_score,
            "artist": artist_score,
            "album": album_score,
            "format": format_score,
            "year": year_score,
            "seeders": seeder_score,
            "contains_track": contains_track,
        },
    )
    if opts.prefer_individual_tracks and release_kind in (ReleaseKind.SINGLE, ReleaseKind.EP):
        total = min(100.0, round(total + INDIVIDUAL_TRACK_BONUS, 2))

    breakdown = ScoreBreakdown(
        title=round(title_score, 4),
        artist=round(artist_score, 4),
        album=round(album_score, 4),
        format=format_score,
        year=year_score,
        seeders=round(seeder_score, 4),
        contains_track=contains_track,
        total=total,
    )

    candidate = ScoredTorrent(
        result=result,
        score=breakdown.total,
        breakdown=breakdown,
        audio_format=audio_format,
        release_kind=release_kind,
    )
    reason = _rejection_reason(
        track,
        result,
        options=opts,
        audio_format=audio_format,
        release_kind=release_kind,
        title_score=title_score,
        artist_score=artist_score,
        name_norm=name_norm,
    )
    return replace(candidate, rejected_reason=reason) if reason else candidate


def _sort_key(candidate: ScoredTorrent, options: MatchOptions) -> tuple[bool, float, int, int, str]:
    return (
        candidate.rejected_reason is not None,
        -candidate.score,
        options.kind_rank(candidate.release_kind),
        -candidate.result.seeders,
        candidate.result.name.casefold(),
    )


def rank_candidates(
    track: Track,
    results: Sequence[TorrentResult],
    *,
    options: MatchOptions | None = None,
) -> list[ScoredTorrent]:
    """Score and rank candidate torrents, de-duplicating repeated listings."""
    opts = options or MatchOptions()
    seen: set[tuple[str, str]] = set()
    scored: list[ScoredTorrent] = []
    for result in results:
        if result.key in seen:
            continue
        seen.add(result.key)
        scored.append(score_torrent(track, result, options=opts))
    return sorted(scored, key=lambda candidate: _sort_key(candidate, opts))


def decide(
    track: Track,
    results: Sequence[TorrentResult],
    *,
    options: MatchOptions | None = None,
) -> MatchDecision:
    """Pick the best acceptable candidate, or explain why there is none."""
    opts = options or MatchOptions()
    candidates = rank_candidates(track, results, options=opts)

    if not candidates:
        return MatchDecision(track=track, reason="no search results")

    best = next(
        (
            candidate
            for candidate in candidates
            if candidate.accepted and candidate.score >= opts.min_match_score
        ),
        None,
    )
    if best is not None:
        return MatchDecision(track=track, candidates=tuple(candidates), best=best)

    top = candidates[0]
    if top.rejected_reason is not None:
        reason = f"best candidate rejected: {top.rejected_reason}"
    else:
        reason = (
            f"best candidate scored {top.score:.1f}, below the {opts.min_match_score:.0f} threshold"
        )
    return MatchDecision(track=track, candidates=tuple(candidates), reason=reason)

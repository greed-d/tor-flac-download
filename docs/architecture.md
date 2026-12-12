# Architecture

flacdl is a pipeline with four replaceable seams: **playlist source**, **search
provider**, **matcher** and (from milestone 3) **download backend**. Everything else
is glue.

```
CSV ──importers──> Track[] ──engine──> MatchDecision ──processor(M4)──> DownloadResult
                              │                    │
                              │                    └── torrent backend (M3)
                              └── search provider (1337x) + matcher
```

## Modules

```
src/flacdl/
├── models.py            # Track, TorrentResult, PlaylistLoadResult, TrackStatus
├── errors.py            # FlacdlError -> ConfigError, PlaylistImportError, SearchError, DownloadError
├── config.py            # Pydantic settings, TOML load/save, env + CLI overrides
├── database.py          # SQLite library: outcomes, resume, retries
├── logging_setup.py     # Rich console + JSON file logging
├── naming.py            # naming-template rendering, safe output paths
├── report.py            # run manifests (JSON / JSONL / CSV)
├── cli.py               # Typer app: config, backend check, search, run
├── importers/
│   ├── base.py          # PlaylistSource protocol
│   └── exportify.py     # alias-tolerant Exportify CSV reader
├── search/
│   ├── base.py          # SearchProvider protocol
│   ├── retry.py         # shared rate limit + retry policy
│   ├── providers.py     # build providers from config
│   ├── x1337.py         # 1337x provider: rate limit, retries, block detection
│   ├── piratebay.py     # TPB provider via the apibay.org JSON API
│   ├── fallback.py      # provider chain (fallback on unavailability)
│   ├── matcher.py       # pure scoring + hard gates + decision
│   └── engine.py        # query construction, album fallback, per-track isolation
├── torrent/
│   ├── base.py          # DownloadBackend protocol, TorrentFile/DownloadStatus
│   ├── qbittorrent.py   # qBittorrent Web API backend
│   └── manager.py       # file selection + download state machine
├── metadata/
│   ├── audio.py         # mutagen probe + FLAC/duration/tag verification
│   └── duplicates.py    # lazy on-disk duplicate index
└── services/
    └── processor.py     # playlist -> search -> download -> verify -> file
```

## Design decisions

**Domain models are plain dataclasses; only configuration is Pydantic.**
`Track`/`TorrentResult` are immutable value objects used across every layer and
need no validation machinery at runtime — they validate the few invariants that
matter in `__post_init__`. Configuration is user-authored input where typed
defaults, range checks and readable error messages genuinely pay off.

**Search providers are dumb, the matcher is pure.** A provider maps a query to
`TorrentResult`s and resolves a magnet on demand. All judgement (format, artist,
album, karaoke, seeder policy, threshold) lives in `matcher.py`, which does no I/O
and is therefore fully unit-tested without mocks. Swapping 1337x for another
tracker means writing one class against `SearchProvider`.

**Scoring is gated, then weighted.** Hard gates reject objectively wrong releases
(wrong artist, lossy audio, karaoke, too few seeders). Remaining candidates get a
0–100 weighted score across seven signals (`[matching.weights]`, normalised so only
ratios matter) and must still clear `search.min_match_score`. This is more
predictable than a single blended score, and rejection reasons are shown to the user.

**Album torrents are compared through their album name.** Most FLAC releases are
albums, so a torrent whose name matches the requested album (edition suffixes such
as *Deluxe*/*Remastered* are ignored) gets "contains the track" evidence and a
title signal of 0.8 instead of being punished for not repeating the track name. The
album search query is only issued when the track query yields nothing acceptable.

**1337x failures are classified, not swallowed.** The `1337x` package returns an
empty result set for Cloudflare challenge pages, which would look like "track not
found" for every track. `x1337.py` therefore verifies empty results once, raises
`SearchError` with a clear message on HTTP 403/429/503 or challenge markers, and
remembers the block so the rest of the run fails fast instead of hammering the
site. No bypass is attempted.

**Rate limiting and retries are provider concerns.** One request at a time, spaced
by `search.request_delay`, with bounded exponential backoff
(`search.max_retries`) and a request timeout (`search.search_timeout`). The engine
does not know about them.

**One bad track never stops the playlist.** `SearchEngine.search_playlist`
converts a provider error into a `MatchDecision(error=True)` and continues; the
CLI reports matched / unavailable / failed separately.

**Configuration precedence:** defaults → file → `FLACDL__SECTION__KEY` env →
CLI flags, all re-validated after merging so an override cannot smuggle an invalid
value in. Secrets are never written back to disk by `config init`/`save`.

**Search providers are interchangeable, with a fallback chain.** `search.provider`
selects the primary; `search.fallback_providers` are tried in order when the primary
is *unavailable* — blocked, unreachable, out of retries. A provider that answers with
zero results is authoritative and does not trigger a fallback (asking a second site
would add noise, not signal). A provider that fails once is skipped for the rest of
the run, and magnets are resolved by the provider that produced the result
(`TorrentResult.source`). The shared `search/retry.py` gives every provider the same
rate limiting and bounded backoff. Providers are plain HTTP clients (`1337x` scraper,
TPB's public `apibay.org` JSON API) — none of them attempts to defeat a challenge.

**One table is the whole state model.** `library.db` stores one row per track, keyed
by the same identity the playlist importer uses. That single key gives resume (skip
`completed`), retry (reload `unavailable`/`failed` as tracks, no CSV needed) and
`status` (counts + rows). The table is deliberately dumb: status, selected torrent,
confidence, path, message, `attempts`, timestamps. Only settled statuses are
persisted, `attempts` increments on every attempt, and `downloaded_at` survives a
later failed retry. A failed write is logged but never fails a download; a database
from a newer flacdl is refused on open.

**Verification is read-only, and separates "worse than useless" from "suspicious".**
A wrong codec or an unreadable file is a *failure* (we did not get what the user
asked for); a duration or tag mismatch is a *warning* that keeps the track completed
but flags it everywhere it is displayed and stored. Duration is the strongest cheap
signal that a release contains the right version, which is why it comes from the
Spotify metadata rather than from the file name. Nothing writes to audio files:
`preserve_original_tags` is implemented by never opening a file for writing.

**Duplicate detection indexes the output directory once per run.** Reading tags for
every file on every track would be unusable on a real collection, so the index is
built lazily on the first lookup and reused; lookups compare normalised artist/title
plus duration, and fall back to the file name for untagged files. An existing file
is never overwritten by the filer (a ` (1)` suffix is added instead), and `--force`
bypasses both the database and the on-disk check.

**Interactive selection is opt-in and only asks when it matters.** `MatchDecision`
can say whether a rival is within `matching.interactive_score_margin` of the winner;
only then does the CLI prompt, and only when stdin is a terminal. The processor takes
a chooser callable rather than importing a prompt, so the decision logic stays
testable and the same pipeline runs headless in scripts. The chosen candidate flows
through `TrackOutcome.winner`, so confidence, the database and the manifest all agree
on which release was used.

**The manifest is a report, not state.** It is written on request (`--manifest`) and
its format follows the file extension (`.json`, `.jsonl`, `.csv`). It contains one
row per processed track with the status, confidence, torrent identity, output path,
message and verification warning — everything needed to review a batch or feed
another tool, without having to query the database.

**Torrents are added stopped-but-metadata-fetching, files are selected, then
resumed.** Most FLAC releases are albums, so qBittorrent would otherwise fetch
gigabytes for one track. A magnet has no file list until metadata is fetched from
peers, and a stopped torrent never contacts peers — so the backend adds magnets with
qBittorrent's `MetadataReceived` stop condition: the torrent runs just long enough
to learn the file list and stops itself, then the requested file is selected and the
torrent resumed. Older clients without that feature are handled by running the
torrent briefly and stopping it again. File matching uses the same normalisation as
track matching plus track-number and format evidence, and refuses to pick a file
whose name does not resemble the title — downloading the wrong track is worse than
failing.

**Downloads are state-machine driven, not sleep-driven.** Every poll checks for
backend errors, completion, stall (no progress *and* no rate for
`stall_timeout_seconds`) and the hard deadline. A failed download is paused, never
deleted, so partial data can be inspected or resumed manually; successful downloads
follow `keep_seeding` / `remove_torrent_after_completion` and always keep the files.

**Transport errors are translated once.** The qBittorrent backend maps auth,
connection and API errors to `DownloadError` messages that name the URL and the
likely fix; transport libraries' retry chatter is suppressed in the logging setup so
one failure reads as one line.

## Extension points

| To add ... | Implement |
|---|---|
| another search provider | `SearchProvider` in `search/base.py`, expose via `SearchEngine` |
| another playlist format | `PlaylistSource` in `importers/base.py` |
| another BitTorrent backend | `DownloadBackend` in `torrent/base.py` (libtorrent later) |
| a different matcher policy | `MatchOptions` (weights, thresholds, album policy) |
| a different file-matching policy | pass a `selector` to `TorrentDownloader` |

## Milestones

1. Foundation — ✅ config, models, CSV, logging, CLI.
2. Search — ✅ provider, scoring, dry-run command.
3. Download backend — ✅ qBittorrent, paused-add + selective file download,
   progress/completion/cancel protocol, seeding and cleanup policy.
4. Processing pipeline — ✅ generator-based processor, per-track isolation,
   provider-wide abort, output naming/moving, `flacdl run` with live progress.
5. Persistence — ✅ SQLite library, resume, `status` and `retry`.
6. Validation — ✅ read-only FLAC verification, duration/tag flags, duplicate index.
7. CLI polish — ✅ live playlist/download progress, manifests, interactive selection.
8. Testing and documentation — ✅ 418 tests, ~96% coverage, README + this document.

## Testing strategy

| Layer | How it is tested |
|---|---|
| Matching / scoring | pure functions, no mocks: fabricated release names against tracks from a real Exportify export |
| Config | real TOML files in `tmp_path`, invalid values asserted by key name; env/CLI override precedence |
| CSV import | real files, including BOM, cp1252 fallback, malformed rows and alternate headers |
| Naming / placing | real filesystem: template rendering, illegal characters, truncation, never overwrite |
| Database | real SQLite in `tmp_path`: records, attempt counting, resume, schema-version guard, reopen |
| Search providers | fakes for the HTTP clients: mapping, retries, no-results, block detection, rate limiting |
| Download manager | `FakeBackend` + `FakeClock`: file selection, metadata fallback, stalls, timeouts, cleanup |
| qBittorrent backend | injected fake client for mapping **plus** a stub Web API server over real HTTP driven by the real `qbittorrent-api` client (auth cookies, add/filePrio/start/delete) |
| Validation | synthetic-but-valid FLAC (STREAMINFO only) and WAV files, so format/duration/tag logic runs against real headers |
| CLI | Typer's `CliRunner` against every command, with provider/backend factories monkeypatched |
| Entry point | `runpy.run_module("flacdl", run_name="__main__")` |

Things that cannot be faked are documented in the README's limitations rather than
pretended to be covered: a real 1337x response, a real torrent swarm (verified once
by hand with two local qBittorrent instances), and the interactive prompt in a real
terminal.

Coverage command: `uv run pytest --cov=flacdl --cov-report=term-missing`
(418 tests, ~96% of statements and branches).
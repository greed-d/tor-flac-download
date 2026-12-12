# flacdl

Find FLAC releases on [1337x](https://1337x.to) for a Spotify playlist exported with
[Exportify](https://exportify.net), score them, and (soon) download only the tracks
you asked for via BitTorrent.

> Use flacdl only for content you are legally allowed to download. It does not
> bypass paywalls, DRM or anti-bot protections.

## Status

| Milestone | State |
|---|---|
| 1. Foundation — config, models, Exportify CSV, logging, CLI skeleton | ✅ done |
| 2. Search — 1337x provider, scoring/matching engine, `flacdl search` | ✅ done |
| 3. Download backend — qBittorrent, selective file download | ✅ done |
| 4. Processing pipeline — CSV → search → download | ✅ done |
| 5. Persistence — SQLite state and resume support | ✅ done |
| 6. Validation — FLAC verification, metadata, duplicate detection | ✅ done |
| 7. CLI polish — Rich progress, reports, interactive selection | ✅ done |
| 8. Testing and documentation | ✅ done |

## Install

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone <this-repo> flacdl && cd flacdl
uv sync --all-groups
uv run flacdl --version
```

Export the playlist you want from Exportify and save the CSV somewhere local.

## Quick start

```bash
# 1. Write a commented default config (~/.config/flacdl/config.toml)
uv run flacdl config init

# 2. Point it at your playlist (or pass --csv to the command)
uv run flacdl config show      # effective config, secrets masked

# 3. Search without downloading anything
uv run flacdl search --csv ~/Music/playlist.csv --limit 10 --show-rejected
```

`search` prints, per track, the selected release, its confidence (0–100), format,
release kind, seeder count and URL. `--json` emits the same information for
scripting. A track is only "matched" when the best candidate passes both the hard
checks (artist, format, seeders, album policy) and the `search.min_match_score`
threshold; otherwise the command explains why.

### 1337x availability

1337x is regularly behind a Cloudflare anti-bot challenge. flacdl never tries to
defeat it. When the site returns a challenge, that provider is marked unavailable
for the rest of the run and the configured fallback providers are used instead
(see below). If every provider is unavailable the run aborts with a clear message
rather than marking every track "not found".

```
ERROR flacdl.search.x1337: 1337x returned HTTP 403 (challenge)
WARNING flacdl.search.fallback: search provider 1337x is unavailable; not using it again this run
```

## Search providers

| Provider | How it is queried | Notes |
|---|---|---|
| `1337x` (default) | HTML through the `1337x` package | richest music catalogue; often Cloudflare-blocked |
| `thepiratebay` | TPB's official JSON API, `apibay.org` | queries the FLAC (104) and audio (100) categories, builds magnets from the info hash; no scraping |

```toml
[search]
provider = "1337x"
fallback_providers = ["thepiratebay"]
```

The fallback is only used when a provider is **unavailable** (blocked, unreachable,
retries exhausted). A provider answering "no results" is trusted, and a provider that
fails once is skipped for the remainder of the run. Set
`fallback_providers = []` to disable the chain, or set
`provider = "thepiratebay"` to use it directly.

## Commands

| Command | Purpose |
|---|---|
| `flacdl run [--csv PATH] [--output DIR] [--dry-run] [--force] [--manifest PATH] [--interactive]` | Full pipeline: search, download the requested track, file it |
| `flacdl status [--status all|completed|unavailable|failed] [--limit N] [--json]` | Show the library: what was downloaded, missed or failed |
| `flacdl verify PATH... [--json]` | Check files are real, readable FLAC and print their audio details |
| `flacdl retry [--status all|unavailable|failed] [--dry-run] [--manifest PATH]` | Re-run tracks that were unavailable or failed |
| `flacdl search [--csv PATH] [--limit N] [--min-score X] [--show-rejected] [--json]` | Rank torrents for each track; download nothing (dry run) |
| `flacdl backend check` | Verify flacdl can reach the configured qBittorrent |
| `flacdl config init [--path PATH] [--force]` | Write the commented default configuration |
| `flacdl config show [--reveal-secrets]` | Print the effective configuration |
| `flacdl config path` | Print the config file that would be used |
| `flacdl --version` | Print the version |

`status` and `retry` arrive with the persistence milestone.

## Downloading the playlist

```bash
flacdl run                          # search + download the configured CSV
flacdl run --csv ~/Music/other.csv --output ~/Music/FLAC
flacdl run --dry-run                # show what would be downloaded
```

`run` processes the playlist in order and shows live progress (current track,
match confidence, download percentage/rate/ETA) plus a final table with one row per
track: status, confidence, selected release and output path (or the reason it was
skipped). Counts are reported as *downloaded / matched / unavailable / failed* —
unavailable means "no good release found", failed means "something went wrong"
(search error, magnet missing, download error, file could not be filed).

Exit code is `0` when nothing failed (unavailable tracks do not fail the run), `1`
if any download failed or the provider/search aborted the run.

## State, resume and retries

Every settled outcome is written to SQLite (`database.path`, default
`~/.local/share/flacdl/library.db`), keyed by the track's stable identity (Spotify id,
or normalised artist/title/album): status, selected torrent, confidence, output path,
message, attempt count and timestamps.

That gives you resume for free:

```bash
flacdl run                 # skips tracks already marked completed
flacdl run --force         # re-download completed tracks anyway
flacdl status              # the whole library, with counts
flacdl status --status failed
flacdl retry               # retry unavailable + failed tracks, no CSV needed
flacdl retry --dry-run     # see what retrying would find, download nothing
```

- Interrupting a run loses at most the track in flight; the next `run` continues
  where it stopped.
- `retry` rebuilds the tracks from the database, so it works without the original
  playlist CSV. Attempts are counted per track, so repeated retries are visible.
- Dry runs never write to the library.
- The database uses WAL mode; a database created by a newer flacdl version is
  refused rather than corrupted. A recording failure is logged but never loses an
  already-downloaded file.

## Validation and duplicate detection

Every downloaded file is inspected with `mutagen` before it is reported as
completed (`downloads.verify_flac`, default on):

- **not usable → failed:** the file is missing, corrupt/unreadable, or not FLAC at
  all (mismatched files are marked failed, not silently accepted);
- **flagged, still completed:** the duration differs from the Spotify metadata by
  more than `matching.duration_tolerance_seconds`, or the file's tags describe a
  different recording. The warning appears in the results table, the log, and the
  library (`flacdl status`), so you can check suspicious files later.

Before downloading, flacdl also checks whether the track already exists in
`general.download_dir` (`downloads.detect_duplicates`, default on) by matching
artist/title (from tags, or the file name when untagged) and duration. A match skips
the download and records the track. The directory is indexed once per run, so this
stays cheap on large libraries. `--force` disables both the database and the
on-disk check.

```bash
flacdl verify ~/Music/FLAC                 # whole collection
flacdl verify ~/Music/FLAC/some/file.flac --json
```

Nothing is ever re-encoded, and tags are only read: `[metadata]
preserve_original_tags` is honoured by not writing to files at all.

## Reports and interactive selection

```bash
flacdl run --manifest run.json     # also .jsonl and .csv
flacdl retry --manifest retry.csv
flacdl run --interactive           # only prompts when the choice is genuinely close
```

The manifest records one row per track — status, confidence, selected torrent
(name, id, provider), output path, message and any verification warning — plus a
summary. The format follows the extension. During a run, progress shows the playlist
bar, per-track counters, and the current download's percentage, rate and ETA.

With `--interactive` (or `matching.interactive = true`), flacdl asks before
downloading when two or more candidates are within
`matching.interactive_score_margin` (default 5.0) of the best score; you can pick a
number, accept the automatic choice, or skip the track. Unambiguous matches never
stop for input, and when stdin is not a terminal the flag is ignored with a note.

Finished tracks are moved out of `general.temp_dir/downloads` into
`general.download_dir` using `[downloads.naming].template` (track number zero-padded,
illegal characters replaced, existing files never overwritten — a ` (1)` suffix is
added). With `matching.normalize_filenames = false` the original filename is kept.
Nothing is ever transcoded.

## Download backend

flacdl downloads through **qBittorrent's Web API** (the default and currently only
backend). Enable *Tools → Options → Web UI* in qBittorrent and point the config at
it:

```toml
[downloads]
backend = "qbittorrent"
url = "http://localhost:8080"
username = "admin"
# Better: export FLACDL__DOWNLOADS__PASSWORD=... instead of storing it here.
```

Check connectivity with `flacdl backend check`.

For each selected torrent flacdl:

1. adds the magnet **stopped**, with qBittorrent's `MetadataReceived` stop condition:
   a stopped torrent never contacts peers, so this lets it fetch just the file list
   and stop again before any payload is downloaded;
2. reads the torrent's file list from qBittorrent;
3. picks the requested FLAC by filename (title, artist, track number, format);
4. de-selects every other file and selects that one;
5. resumes, then polls until the file completes — a stall
   (`downloads.stall_timeout_seconds`) or the hard limit
   (`downloads.download_timeout_seconds`) is reported as a failure;
6. keeps seeding or removes the torrent afterwards
   (`keep_seeding`, `remove_torrent_after_completion`). Files are never deleted.

Data is written under `general.temp_dir/downloads`; moving and renaming into
`general.download_dir` according to `[downloads.naming]` comes with validation
(M6). No audio is ever re-encoded.

If a torrent has no FLAC file, or none of its files look like the requested track,
the download is abandoned (torrent paused, data left for inspection) instead of
grabbing an unrelated file.

## Configuration

TOML, validated on load. Generate it with `flacdl config init`; the file is created
on first launch if missing. See [`config.example.toml`](config.example.toml) for
every key with comments. Precedence, lowest to highest:

1. built-in defaults
2. the config file (`--config`, else `$FLACDL_CONFIG`, else `./flacdl.toml`,
   else the platform config directory)
3. environment variables `FLACDL__SECTION__KEY`
   (e.g. `FLACDL__SEARCH__MIN_SEEDERS=1`, `FLACDL__DOWNLOADS__PASSWORD=...`)
4. command-line flags

Invalid or unknown keys fail loudly with the file and key named:

```
/home/you/.config/flacdl/config.toml: search.min_seeders: Input should be greater than or equal to 0
```

### Matching rules in short

* hard rejections: too few seeders, lossy audio when `prefer_flac` is on, artist
  mismatch, requested title/album absent, karaoke/tribute versions, album releases
  when `allow_album_downloads = false`;
* weighted score over title, artist, album, format, year, seeders and
  "contains the track" evidence (`[matching.weights]`);
* album torrents are considered through their album name, so a full-album release
  can win when no individual track is good enough;
* individual tracks get a small bonus when `prefer_individual_tracks = true`;
* album fallback search only runs when the track search produced nothing acceptable.

## Development

```bash
uv run pytest                                     # 418 tests
uv run pytest --cov=flacdl --cov-report=term-missing   # ~96% line/branch coverage
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

External services are faked, not mocked blindly: `1337x` and the Pirate Bay API are
represented by a fake provider, qBittorrent by an in-memory backend **and** a stub
HTTP server driven through the real `qbittorrent-api` client, and audio by
synthetic-but-valid FLAC/WAV files (real stream parameters, no binary fixtures).
See [`docs/architecture.md`](docs/architecture.md) for the full testing strategy.

## Known limitations

- **Tag writing is not implemented.** `metadata.write_missing_tags` is accepted but
  ignored; flacdl never writes to your audio files.
- **qBittorrent is the only download backend.** `downloads.backend = "libtorrent"`
  validates but is refused at runtime.
- **One track at a time.** `downloads.max_concurrent_downloads` is not used yet;
  downloads are sequential.
- **1337x is often unreachable** from a given network; the Pirate Bay fallback
  covers the common case, but its catalogue is thinner.
- Interactive selection is tested but was never driven by hand in a real terminal.
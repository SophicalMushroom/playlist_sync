# playlist-sync

CLI tool that keeps a local MP3 master library in sync with a YouTube playlist—plus local-only and YouTube-removed tracks—using SQLite, an oldest-first `MasterPlaylist.m3u8` file, confidence-scored ID3 tagging, and Syncthing-friendly mirroring to Android.

---

## Common Everyday Workflows

Once your library is initialized or migrated and the project environment is activated, you can run `playlist-sync` from **any directory**. Library selection order is `--library <PATH>`, `PLAYLIST_SYNC_LIBRARY`, a library in the current directory, then the saved default library path in the app's `config.json`. See [Installation](#installation-with-uv) for setup.

### 1. Sync new YouTube songs & local Explorer drops

```bash
# Preview what would be downloaded, adopted, orphaned, or marked removed
playlist-sync sync --dry-run

# Run full sync (prompts to confirm before applying)
playlist-sync sync

# Apply immediately without prompting
playlist-sync sync -y

# Sync a different library (or select one explicitly)
playlist-sync --library "D:/Music/SongsB" sync
```

What `sync` does automatically:
- **New YouTube songs:** Downloads as `.mp3` keeping the downloaded title as the filename (only unsafe filesystem characters removed), embeds `TXXX:youtube_id`, enriches ID3 metadata (`Title`, `Artist`, `Album`, multiple `Genre` values, square-cropped cover art), and updates `MasterPlaylist.m3u8`.
- **Files dropped directly into `Songs/`:** Adopts any untracked `.mp3` files as `manual` tracks (ordered by modified time at the end) and enriches their ID3 tags.
- **Files deleted from `Songs/`:** Marks them `removed` in SQLite so future syncs **never re-download** them.
- **Videos deleted/privated on YouTube:** Marks them `orphaned` while keeping the MP3, tags, and playlist position intact (and automatically reactivates them if restored later).

If any new tracks receive uncertain MusicBrainz matches, `playlist-sync` notifies you immediately after syncing.

### 2. Review uncertain metadata matches

```bash
playlist-sync review
```

Shows each flagged track alongside its candidate matches — MusicBrainz/AcoustID first by score, then any Gemini match (always listed, with its self-reported score marked `(unverified)` since it is never directly compared with catalog scores) — with title, artist, album, genres, year, provider, confidence score, and duration comparison. You can:
- Enter `1` / `2` / `3` to accept a candidate and lock tags (unknown fields a candidate doesn't supply are merged with — not cleared from — the track's current tags; existing embedded artwork and year are preserved)
- Press `e` to edit Title / Artist / Album manually and lock tags
- Press `k` to keep the current fallback tags and lock them
- Press `r` to reject the candidate(s)
- Press `s` to skip for later or `q` to quit

Locked tracks are never overwritten by future `sync` or `enrich` runs.

### 3. Search and inspect your library

```bash
# List all tracks with positions, tags, and status
playlist-sync list

# Search by title, artist, album, or filename
playlist-sync list -s "yanni"

# Show only manual (never on YouTube) or orphaned (removed from YouTube) songs
playlist-sync list --source manual
playlist-sync list --status orphaned

# Show only tracks waiting for metadata review
playlist-sync list --review-pending

# Overall summary and pending review alert
playlist-sync status
```

**Referencing a song:** Commands that take a `SONG` (`tag`, `move`, `remove`, and the `--after` / `--before` options) accept its 1-based position (the **Pos** column in `list`, e.g. `playlist-sync tag 52 --genre "Pop"`), `#<id>` or `id:<id>` (database track ID, e.g. `id:665`), a YouTube video ID, or part of the title/filename (e.g. `"Popcorn"`). If a title matches more than one track, you are shown the matches and asked to pick one (in `tag`, you can also enter `a` to select all matches). Positions shift after `move` or `remove`, so check `playlist-sync list` first. (`restore` only searches removed tracks, so it takes `#<id>` / `id:<id>`, a YouTube ID, or a title instead of a position.)

### 4. Add local MP3s at a specific position

```bash
# Add one or more MP3s to the end
playlist-sync add "C:/Downloads/Track 1.mp3" "C:/Downloads/Track 2.mp3"

# Insert right after an existing song
playlist-sync add "C:/Downloads/Rare Track.mp3" --after "Yanni - Aria"

# Insert at an exact 1-based playlist position
playlist-sync add "C:/Downloads/Intro.mp3" --at 1
```

### 5. Reorder songs (without renaming any files)

Because order lives in SQLite and `MasterPlaylist.m3u8`, moving songs is instantaneous and never renames MP3 files on disk:

```bash
# Move a manual/orphaned song after another track
playlist-sync move "Little Bo Peep" --after "Yanni - Aria"

# Move by current 1-based position number
playlist-sync move 52 --to 10

# Move to the very start or end
playlist-sync move "Rare Track" --top
playlist-sync move "Rare Track" --bottom
```

*(Note: Active YouTube tracks follow your YouTube playlist order on the next `sync`, while `manual` and `orphaned` tracks stay anchored behind their preceding YouTube song.)*

### 6. Edit ID3 tags manually

```bash
# Interactively edit one or more tracks by name, position, or track ID (#id / id:<id>)
# (behaves like the 'e' edit option in 'review' and locks each track)
playlist-sync tag "Popcorn 2002" 52 id:665

# Or fix tags non-interactively across one or more tracks and lock them
playlist-sync tag "Popcorn 2002" --title "Popcorn" --artist "Fisher Price" --year 2002

# Set multiple genres (replaces the track's current genre list)
playlist-sync tag "Popcorn 2002" --genre "Pop, Dance"

# Embed custom square-cropped cover art
playlist-sync tag 52 --art "C:/Downloads/cover.jpg"

# Unlock a track so 'enrich' can re-check it later
playlist-sync tag 52 --unlock
```

### 7. Remove or restore a song

```bash
# Delete the MP3 and ignore its YouTube ID so sync won't re-download it
playlist-sync remove "Some Song"

# Remove by position without confirmation prompt
playlist-sync remove 42 -y

# Allow a previously removed YouTube song to be re-downloaded on next sync
playlist-sync restore "Some Song"
playlist-sync sync
```

### 8. Sync PC → Android with Syncthing (Windows or Linux)

`playlist-sync` automatically maintains `.stignore` inside your library folder so `.playlist_sync.db`, `.playlist_sync.log`, and temp download files stay on your PC while your MP3s and `MasterPlaylist.m3u8` sync cleanly to Android:

1. **Desktop (Windows or Linux):** Share `Songs/` in Syncthing with Folder Type set to **Send Only**.
2. **Android phone:** Accept the folder into `/storage/emulated/0/Music/Songs` with Folder Type set to **Receive Only**.
3. **Android player:** Open `MasterPlaylist.m3u8` in a player that reads UTF-8 M3U8 playlists with relative paths (such as Musicolet, Poweramp, Symfonium, or VLC).

---

## Requirements & Dependencies

### System / External Binaries

| Binary | Required? | Purpose |
|---|---|---|
| **Python 3.10+** | Required | Runtime for `playlist-sync` |
| **FFmpeg** (`ffmpeg` on PATH) | Required | Used by `yt-dlp` to extract and encode downloaded audio to MP3 |
| **Deno** (`deno` on PATH) | Required | JavaScript runtime used by `yt-dlp` to solve YouTube extraction challenges |
| **Chromaprint (`fpcalc`)** | Optional | Audio fingerprinting for AcoustID matching on badly named local MP3s |

### Python Dependencies

Declared in `pyproject.toml` and installed automatically by uv:
- `typer>=0.12` — Type-hinted CLI framework
- `rich>=13.7` — Formatted tables, status panels, prompts, and console logging
- `yt-dlp[default]>=2025.1` — YouTube playlist and audio metadata extraction/downloading
- `mutagen>=1.45` — Reading/writing ID3v2 tags, durations, cover art, and `TXXX:youtube_id`
- `pillow>=10.0` — Center-cropping fallback YouTube thumbnails to 1:1 square JPEG cover art
- `requests>=2.31` — MusicBrainz API, Cover Art Archive, and (when configured) Gemini API lookups

Optional Python extras:
- `fingerprint` — Installs `pyacoustid` for optional AcoustID fingerprinting (requires `fpcalc` + an AcoustID API key)
- `dev` — Installs `pytest` for running the offline test suite

### Installation with uv

1. [Install uv](https://docs.astral.sh/uv/getting-started/installation/). On Windows, you can use:

   ```powershell
   winget install --id=astral-sh.uv -e
   ```

   On Linux, use the official installer:

   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

   Open a new terminal if `uv` is not found.

2. On Windows or Linux, from the project directory, create the environment and install the project and its test dependencies:

```text
cd playlist_sync
uv sync --extra dev
```

uv uses `pyproject.toml` to determine the Python version and dependencies, downloading a compatible Python version if needed. It creates a local `.venv` and a `uv.lock` file with resolved dependency versions. The `.venv` is not committed; the lockfile can be used to reproduce the dependency versions.

For optional audio fingerprinting, include the extra when syncing:

```text
uv sync --extra dev --extra fingerprint
```

uv installs Python packages only; install FFmpeg, Deno, and (if needed) Chromaprint separately and make sure they are on your PATH. On Linux, use your distribution's package manager for FFmpeg and Chromaprint; see the [Deno installation guide](https://docs.deno.com/runtime/getting_started/installation/) for Deno.

3. Activate the environment in each new terminal to use `playlist-sync` from any directory:

   ```powershell
   # Windows PowerShell
   .\.venv\Scripts\Activate.ps1
   ```

   ```bash
   # Linux or macOS
   source .venv/bin/activate
   ```

   Then run `playlist-sync --help`. Alternatively, without activation, run `uv run playlist-sync --help` from the project directory. To leave an activated environment, run `deactivate`.

---

## First-Time Setup & Migration

### Option A: Migrating an existing `metadata.json` + numbered (`00001 - `) library

```bash
# 1. Preview migration without modifying anything
playlist-sync migrate --legacy-metadata metadata.json --dry-run

# 2. Migrate to SQLite, remove '00001 - ' prefixes, import existing ID3 genres,
#    embed TXXX:youtube_id, create MasterPlaylist.m3u8 & .stignore
playlist-sync migrate --legacy-metadata metadata.json

# 3. Verify everything matches 1:1
playlist-sync doctor

# 4. Enrich existing songs, including YouTube-first genres plus genres from accepted
#    MusicBrainz matches, in resumable batches (Ctrl+C safe)
playlist-sync enrich --limit 100
playlist-sync review
```

Genre values are stored as multiple ID3 `TCON` values. Enrichment keeps YouTube genres first and adds distinct genres from an accepted MusicBrainz match; manual `--genre` values are comma-separated and replace the current list.

### Option B: Starting a brand-new library

```bash
playlist-sync init \
  --playlist-url "https://www.youtube.com/playlist?list=PLxxxx" \
  --library "C:/Users/me/Documents/Songs"
```

### Moving your master library to Linux

Copy your `Songs/` folder (including `.playlist_sync.db`) to your Linux machine, set up and activate the project environment as described in [Installation](#installation-with-uv), ensure `ffmpeg` and `deno` are on PATH, and register the new path:

```bash
playlist-sync --library ~/Music/Songs config --set-default
playlist-sync doctor
```

Because SQLite stores relative paths and `MasterPlaylist.m3u8` uses `/` separators, everything works identically on Linux.

### Database schema updates

Opening a library (any command) automatically applies any pending SQLite schema migration in a single transaction — it rolls back entirely on failure, is safe to re-run, and creates a backup (`.playlist_sync.db.pre-v2.bak`, `.playlist_sync.db.pre-v3.bak`) before each migration runs. Schema v3 adds the `fallback_retry` enrichment status and an `enrichment_error` column. No manual steps or confirmation are required.

---

## Occasional & Advanced Commands

### Export to a USB drive or external folder

```bash
# Mirror MP3s and MasterPlaylist.m3u8 to a USB drive (preview first)
playlist-sync export "E:/Music" --dry-run
playlist-sync export "E:/Music"

# Add '00001 - ' prefixes ONLY on the USB export (for car stereos that sort by filename)
playlist-sync export "E:/Music" --numbered -y
```

### Health check, logging, and settings

```bash
# Check for missing files, untracked MP3s, missing tags, or stale temp files
playlist-sync doctor
playlist-sync doctor --fix

# Run any command with verbose debug logging on console (info trail is always saved to Songs/.playlist_sync.log)
playlist-sync -v sync --dry-run
playlist-sync -v enrich --limit 20

# Reconcile only local Explorer drops/deletes without contacting YouTube
playlist-sync sync --skip-youtube

# View or update settings (browser cookies, AcoustID key, confidence thresholds, Gemini key/model)
playlist-sync config --cookies-browser firefox
playlist-sync config --cookies-browser none
playlist-sync config --acoustid-key "YOUR_KEY"
playlist-sync config --confidence-auto 0.88 --confidence-review 0.60
playlist-sync config --gemini-key "YOUR_GEMINI_API_KEY"
playlist-sync config --clear-gemini-key
```

### Running tests

```bash
uv run --extra dev pytest
```

Run this from the project directory; `--extra dev` ensures pytest is installed.

---

## How Metadata Enrichment Works

Locked tracks are always skipped so curated metadata is preserved. For unlocked tracks, `enrich` processes the queue in chunks (default **50 tracks**, matching Gemini's batch size), saving results to ID3 and SQLite after each chunk so pressing `Ctrl+C` preserves all completed chunks.

Within each chunk, enrichment follows a tiered flow (if any provider fails or errors, a warning is logged and enrichment continues to the next tier):

```text
Tier 1 — YouTube metadata / existing MP3 tags (filename stem only as a last resort)
  -> clean title & artist (used as default / conservative fallback tags)
Tier 2 — Optional AcoustID audio fingerprint (when acoustid_api_key is configured)
  -> requires `fpcalc` + `fingerprint` extra (fails loudly with install instructions if missing)
  -> follow-up MusicBrainz recording lookup (`/ws/2/recording/{mbid}`) for album, year, genres,
     duration, and Cover Art Archive URLs (top 1 hit if >= 0.88, or top 3 unique MBIDs if >= 0.60)
       ├── High confidence (>= confidence_auto) -> auto_tagged (skips Tier 3; if MB recording
       │                                           lookup failed and Gemini is enabled, sends
       │                                           AcoustID title/artist to Tier 4 to backfill
       │                                           missing album/genres/year while keeping
       │                                           AcoustID title/artist as final)
       └── Below auto threshold / miss / error  -> proceed to Tier 3
Tier 3 — MusicBrainz text search (+ Cover Art Archive), merged & deduplicated with Tier 2 by MBID
       ├── High confidence (>= confidence_auto) -> auto_tagged (skips Tier 4)
       └── Below auto threshold / miss / error  -> proceed to Tier 4
Tier 4 — Optional Gemini AI fallback (batched up to 50 tracks; also backfills missing
         album/genres/year for AcoustID hits whose MusicBrainz lookup failed)
Tier 5 — Finalize ID3 + SQLite:
       ├── Gemini match on unenriched AcoustID  -> pending_review (`acoustid+gemini` first,
       │   (>= confidence_review)                  keeping AcoustID title/artist + Gemini
       │                                           album/genres/year)
       ├── Gemini match                         -> pending_review (Gemini first + top 3 catalog)
       ├── Best catalog >= confidence_review    -> pending_review (top 3 catalog; enriched AcoustID
       │                                           candidates shown as `acoustid+musicbrainz`)
       └── No match (safe fallback tags; never wipes existing fields):
            ├── All enabled providers returned no match -> fallback_only
            └── Any enabled provider errored / --offline -> fallback_retry
```

- **Non-destructive fallback tags:** Whenever a track falls back to YouTube/existing metadata (or the filename stem when no metadata is available), `playlist-sync` writes safe tags immediately with `clear_blank_standard=False`, so existing `artist`, `album`, `genres`, or `release_year` tags are never erased by blank fallback values.
- **`fallback_retry` vs `fallback_only`:** Tracks where AcoustID, MusicBrainz, or Gemini errored (e.g., HTTP `503`/`429`, network error, or open circuit breaker) are tagged with safe fallbacks *and* marked `fallback_retry` (with the reason saved in `enrichment_error`). The next `playlist-sync enrich` retries both `pending` and `fallback_retry` tracks automatically, and `playlist-sync status` displays retryable counts when present. Tracks where every enabled provider responded cleanly with no match are marked `fallback_only` and are only rechecked when you pass `--recheck-fallbacks`.
- **AcoustID prerequisites:** When `acoustid_api_key` is empty, Tier 2 is skipped silently. When `acoustid_api_key` is configured and you run online enrichment (`enrich`, `sync`, `add`), `playlist-sync` fails loudly upfront if `fpcalc` is not on `PATH` or the `fingerprint` extra (`pyacoustid`) is not installed. `--offline` and `--no-enrich` skip this check.
- **Circuit breakers & rate limits:** AcoustID is rate-limited to `0.4s` between requests and opens its run-level breaker after **3 consecutive** API/network failures (`FingerprintGenerationError` skips only the unreadable file without tripping the breaker). MusicBrainz recording lookups (Tier 2) and text searches (Tier 3) share the `1.1s` limiter and a run-level breaker that opens after **3 consecutive** transient failures (`503`, `429`, `5xx`, network/JSON error). Gemini opens its breaker after **1 failed batch** (once its retries are exhausted). Remaining tracks in the run skip open providers and fall back to `fallback_retry`.
- **Cover art & release-group fallbacks:** Every path (auto-tag, review acceptance, fallback) keeps existing embedded art untouched -> Cover Art Archive **release** cover (`/release/{id}/front-500`) -> Cover Art Archive **release-group** cover (`/release-group/{id}/front-500`) -> cropped square YouTube thumbnail (using `raw_yt_thumbnail`, or probing `i.ytimg.com` `maxresdefault`/`sddefault`/`hqdefault` from `youtube_id`, trimming any 4:3 letterbox bars) -> skip if none. Release year prefers the picked release's `date`, falling back to `release-group.first-release-date`, then Tier 1 metadata.
- **MusicBrainz 503 / rate limits:** By default, each search or recording lookup makes one attempt; run `playlist-sync config --musicbrainz-attempts 4` to retry with increasing delays (saved in the library database).
- **Progress output & audit logs:** `enrich` (and `add` when enriching) prints active providers, batch/Gemini progress, and per-track outcomes (`auto` with winning provider, confidence score, enriched fields, and cover source; `review` with proposed candidate, score, and raw title; `retry`/`fallback` with compact reason codes such as `mb:breaker`, `mb:503`, `gemini:empty`, `offline`, or `no_match`), followed by a run summary of sources, cover art coverage, elapsed time, and any tripped circuit breakers. `Songs/.playlist_sync.log` always records the `INFO` decision trail for every track, and passing `-v` / `--verbose` includes `DEBUG` query strings, candidate score breakdowns, and per-field provenance.

Common `enrich` options:

```bash
# Default: process pending and fallback_retry tracks in Ctrl+C-safe chunks
playlist-sync enrich

# Skip all online lookups (MusicBrainz/AcoustID/Gemini), apply local/YouTube/filename
# fallback tags immediately, and mark tracks fallback_retry for a later online run
playlist-sync enrich --offline          # alias: --fallback-only

# Also re-check tracks previously marked fallback_only
playlist-sync enrich --recheck-fallbacks

# Send all enriched tracks to review instead of auto-tagging or fallback-only/retry
# (also supported on `init`, `sync`, and `add`)
playlist-sync enrich --force-review

# Backfill missing cover art (APIC) on existing MP3s without changing text tags or lock state
playlist-sync enrich --missing-art

# Fast cover-art backfill using YouTube thumbnails directly (skips MusicBrainz lookups)
playlist-sync enrich --missing-art --no-musicbrainz
```

### Optional Gemini fallback enrichment

When MusicBrainz/AcoustID don't reach the automatic-tag confidence threshold — or when AcoustID finds a match whose MusicBrainz recording lookup fails — `playlist-sync` can optionally ask Google's Gemini API to identify the track (returning title, artists, album, genres, and `release_year`) — useful for poorly tagged uploads or filling in missing catalog fields. For unenriched AcoustID hits, Gemini is given AcoustID's title and artist, AcoustID's title and artist are kept as final, and Gemini is only used to backfill missing `album`, `genres`, and `release_year` (without overwriting existing local/YouTube fields). This is **off by default** and only runs once a Gemini API key is configured:

```bash
# Enable: set an API key (get one from https://aistudio.google.com/apikey)
playlist-sync config --gemini-key "YOUR_GEMINI_API_KEY"

# Optionally choose a different model (default shown)
playlist-sync config --gemini-model "gemini-4-helium"

# Disable again later
playlist-sync config --clear-gemini-key

# Or just skip it for a single run, even with a key configured
playlist-sync sync --no-gemini
playlist-sync enrich --no-gemini
playlist-sync add song.mp3 --no-gemini
```

Notes:
- The key is stored as **plaintext** in the library's `.playlist_sync.db`; it is masked in `playlist-sync config` output and never written to logs or error messages, but anyone who can read/copy/back up the database file can read it. Treat library backups accordingly.
- `sync`, `enrich`, and multi-file `add` batch unresolved tracks in each chunk into Gemini requests of up to ~50 tracks to stay well under the free tier's per-minute request limit. If a batch exhausts its retries (e.g. HTTP `429`/`503`), the Gemini circuit breaker opens for the rest of the run — skipping remaining batches and marking those unresolved tracks `fallback_retry` instead of repeatedly retrying.
- Only the filename, a cleaned title/artist guess, and existing tags are sent — never the full file path, a YouTube URL, the raw uploader name, or audio. Gemini is asked to answer purely from its own knowledge (no web browsing/search grounding) and to say so when it doesn't recognize a song rather than guessing.
- Except when backfilling missing `album`/`genres`/`release_year` for a high-confidence AcoustID hit whose MusicBrainz lookup failed (which still `auto_tagged`s with AcoustID's title and artist, even if Gemini errors or returns `not_found`), every Gemini match is queued for review like any other uncertain match — its confidence is self-reported by the model and is never compared with MusicBrainz/AcoustID scores. Standalone Gemini candidates are listed first in `playlist-sync review` and labeled `(unverified)`, while AcoustID hits enriched by Gemini are shown as `acoustid+gemini`.
- `gemini-4-helium` is currently free of charge on the Gemini API free tier and supports structured JSON output (verified against https://ai.google.dev/gemini-api/docs/pricing and https://ai.google.dev/gemini-api/docs/rate-limits at the time of writing). Google's free tier terms may permit using submitted content to improve their products, and free-tier eligibility is not a guarantee you won't be billed — check your Google Cloud project's billing and quota settings. Model names, pricing, and rate limits can change over time; `playlist-sync` cannot enforce or verify your Google billing configuration for you.

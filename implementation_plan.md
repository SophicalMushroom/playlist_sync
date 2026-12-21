# Playlist Sync v2 — Implementation Plan

Overhaul `playlist_sync` into a cross-platform (Windows & Linux) Typer CLI backed by SQLite, `.m3u8` playlist ordering, and a confidence-scored ID3 metadata enrichment pipeline—designed around `C:\Users\ditta\Documents\Songs` as the single master library mirrored one-way to Android via Syncthing.

---

## 1. Key Architectural Decisions

| Area | New Design | Replaces / Fixes |
|---|---|---|
| **State storage** | SQLite DB (`.playlist_sync.db` inside library root, `DELETE` journal mode, excluded from Syncthing via `.stignore`) + backup `TXXX:youtube_id` ID3 tag on every MP3 | [metadata.json](file:///c:/Users/ditta/Documents/playlist_sync/metadata.json) in code repo; non-atomic JSON writes in [metadata.py](file:///c:/Users/ditta/Documents/playlist_sync/metadata.py#L76-L78) |
| **Ordering & filenames** | Flat `Songs/` folder (`.mp3` only) preserving downloaded/original filenames (only problematic/special filesystem characters removed; no `00001 - ` prefixes); oldest-first `MasterPlaylist.m3u8` (`1 → N`) generated from SQLite `position` | Cascading renames in [sync.py](file:///c:/Users/ditta/Documents/playlist_sync/sync.py#L120-L140); broken orphaned-song placement in [sync.py](file:///c:/Users/ditta/Documents/playlist_sync/sync.py#L105-L106) |
| **Phone & USB sync** | **Syncthing** (`Send Only` desktop → `Receive Only` Android) + simplified `export <dir> [--numbered]` for USB drives | Complex [device.py](file:///c:/Users/ditta/Documents/playlist_sync/device.py) registry + Windows rename-collision bug ([device.py](file:///c:/Users/ditta/Documents/playlist_sync/device.py#L81-L90)) |
| **CLI framework** | **Typer + Rich** with neat formatted output/tables and clear, readable logging (`--verbose` + `.playlist_sync.log`), discoverable from any working directory (`--library`, env var, `cwd`, or saved default library pointer) | [cli.py](file:///c:/Users/ditta/Documents/playlist_sync/cli.py) Click CLI locked to `cwd` |
| **Metadata enrichment** | Tiered pipeline (YouTube JSON / optional AcoustID → clean/parse → MusicBrainz + Cover Art Archive) with confidence thresholds, YouTube-first genre collection plus distinct genres from accepted MusicBrainz matches, `review` queue (with automatic user notifications when review is needed), square-cropped thumbnail fallback, and locked user tags | Untagged MP3s (currently only `TSSE` encoder tag) |
| **yt-dlp robustness** | `sys.executable -m yt_dlp`, UTF-8 subprocess decoding, no `--playlist-items 1-2000` cap (YouTube supports 5,000), temp staging dir, single-fetch sync | Hardcoded `"yt-dlp"` & `1-2000` cap in [download.py](file:///c:/Users/ditta/Documents/playlist_sync/download.py#L13-L28); double fetch in [cli.py](file:///c:/Users/ditta/Documents/playlist_sync/cli.py#L334-L347) |

---

## 2. Proposed Project Layout & Dependencies

Move modules into an installable package layout while preserving the `playlist-sync` console entry point in [pyproject.toml](file:///c:/Users/ditta/Documents/playlist_sync/pyproject.toml):

```text
playlist_sync/
├── pyproject.toml
├── README.md
├── src/playlist_sync/
│   ├── __init__.py
│   ├── cli.py          # Typer app + Rich formatting & logging setup
│   ├── config.py       # Library discovery, user app-dir pointer, .stignore writer
│   ├── db.py           # SQLite schema, migrations, atomic transactions
│   ├── youtube.py      # yt-dlp wrapper (playlist fetch, single-video JSON, audio download)
│   ├── cleaning.py     # Filename cleaning, noise stripping, Artist/Title/feat. parsing
│   ├── tagging.py      # mutagen ID3 read/write + Pillow 1:1 thumbnail cropping
│   ├── enrich.py       # Tiered enrichment pipeline & MusicBrainz/AcoustID scoring
│   ├── playlist.py     # MasterPlaylist.m3u8 generator
│   ├── sync.py         # Disk ↔ YouTube ↔ SQLite reconciliation engine
│   ├── export.py       # Simplified local/USB folder mirror (--numbered optional)
│   └── migrate.py      # One-time migration from legacy metadata.json + 00001 files
└── tests/
    ├── conftest.py
    ├── test_cleaning.py
    ├── test_enrich.py
    ├── test_sync.py
    ├── test_playlist_and_export.py
    ├── test_migrate.py
    └── test_cli.py
```

**Dependencies in [pyproject.toml](file:///c:/Users/ditta/Documents/playlist_sync/pyproject.toml) (to be documented in `README.md`):**
- Runtime: `typer>=0.12`, `rich>=13.7`, `yt-dlp[default]>=2025.1`, `mutagen>=1.45`, `pillow>=10.0`, `requests>=2.31`
- Optional extra `[project.optional-dependencies]`:
  - `fingerprint = ["pyacoustid>=1.3"]`
  - `dev = ["pytest>=8.0"]`
- External binaries: `ffmpeg` (required for MP3 conversion), `deno` (for yt-dlp JS challenge solving), optional `fpcalc` (only if AcoustID fingerprinting is configured).
- **Documentation note:** `README.md` will explain every Python dependency, optional extra, and external binary (`ffmpeg`, `deno`, `fpcalc`) along with installation steps for Windows and Linux.

---

## 3. SQLite Schema (`.playlist_sync.db`)

Stored inside the library folder (`Songs/.playlist_sync.db`) with `PRAGMA journal_mode=DELETE` and `PRAGMA foreign_keys=ON` so only one DB file exists on disk and stays cleanly ignorable by Syncthing. All file paths stored are **relative** to the library root using forward slashes (`/`).

### Tables
1. **`settings`** (`key TEXT PRIMARY KEY, value TEXT NOT NULL`)
   - `schema_version`, `playlist_url`, `cookies_browser` (default `"firefox"`, accepts `"none"`, `"chrome"`, etc. or cookies file path), `acoustid_api_key`, `confidence_auto` (`0.88`), `confidence_review` (`0.60`), `duration_tolerance_sec` (`60.0`).
2. **`tracks`**
   - `id INTEGER PRIMARY KEY AUTOINCREMENT`
   - `youtube_id TEXT UNIQUE` (`NULL` for manual tracks)
   - `file_path TEXT UNIQUE` (`NULL` when `status = 'removed'`)
   - `source TEXT NOT NULL` (`'youtube'` | `'manual'`)
   - `status TEXT NOT NULL` (`'active'` | `'orphaned'` | `'removed'`)
   - `position INTEGER` (1-indexed for `active` and `orphaned`; `NULL` for `removed`)
   - `anchor_youtube_id TEXT` (preceding active YouTube video ID for `manual` and `orphaned` tracks so they keep their relative slot when YouTube reorders)
   - `title TEXT`, `artist TEXT`, `album TEXT`, `genres TEXT NOT NULL DEFAULT '[]'` (JSON array), `release_year INTEGER`, `duration_sec REAL`
   - `raw_yt_title TEXT`, `raw_yt_uploader TEXT`
   - `enrichment_status TEXT NOT NULL` (`'pending'` | `'auto_tagged'` | `'pending_review'` | `'reviewed'` | `'fallback_only'`)
   - `enrichment_confidence REAL`
   - `tags_locked INTEGER NOT NULL DEFAULT 0`
   - `added_date TEXT NOT NULL`, `orphaned_at TEXT`, `removed_at TEXT`, `last_seen_at TEXT`
3. **`enrichment_candidates`**
   - `id INTEGER PRIMARY KEY AUTOINCREMENT`
   - `track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE`
   - `provider TEXT NOT NULL` (`'musicbrainz'` | `'acoustid'` | `'youtube'`)
   - `mb_recording_id TEXT`, `mb_release_id TEXT`
   - `candidate_title TEXT`, `candidate_artist TEXT`, `candidate_album TEXT`, `candidate_genres TEXT NOT NULL DEFAULT '[]'` (JSON array), `candidate_year INTEGER`, `candidate_duration_sec REAL`, `cover_art_url TEXT`
   - `score REAL NOT NULL`, `score_breakdown_json TEXT`, `status TEXT NOT NULL` (`'pending'` | `'accepted'` | `'rejected'`)
   - `created_at TEXT NOT NULL`
4. **`sync_runs`**
   - Audit log of sync timestamps and counts (`added`, `orphaned`, `reactivated`, `adopted`, `removed`, `errors`).

---

## 4. Tiered Metadata Enrichment & Tagging Pipeline

```mermaid
flowchart TD
    In["Track Input (YouTube JSON or Local MP3)"] --> Lock{"tags_locked = 1?"}
    Lock -- Yes --> Done["Skip Enrichment (Preserve Curated Tags)"]
    Lock -- No --> T1["Tier 1: Extract Raw Metadata (yt-dlp fields, ID3 tags, optional AcoustID)"]
    T1 --> T2["Tier 2: Clean Strings (strip noise suffixes, keep Remix/Live, split Artist and Title, move feat. to Artist)"]
    T2 --> T3["Tier 3: Query MusicBrainz + Cover Art Archive (1 req/sec rate limit)"]
    T3 --> Score["Score Candidate (title + artist + duration tolerance + version guard)"]
    Score --> High{"Score >= 0.88 and duration OK?"}
    High -- Yes --> WriteHigh["Write Canonical ID3 Tags + Genre Union + Cover Art; mark auto_tagged"]
    High -- No --> Mid{"Score >= 0.60?"}
    Mid -- Yes --> Queue["Save Candidate in SQLite as pending_review + Apply Safe Fallbacks"]
    Mid -- No --> Fallback["Apply Fallbacks Only; mark fallback_only"]
```

### Concrete Rules
1. **Filename preservation (`cleaning.py`):**
   - Disk filenames preserve the downloaded/original name—**only problematic and special filesystem characters are removed** (illegal `< > : " / \ | ? *`, control/non-ASCII chars, collapsed whitespace).
   - Metadata enrichment **never renames files on disk** and never strips `(Official Video)` or artist names from the filename; all title/artist cleanup applies strictly to ID3 tags.
   - Only in the rare case where an incoming file would overwrite a different track with the exact same filename on disk, append a minimal unique suffix (`[<youtube_id>]` or `(2)`) to prevent data loss.
2. **String cleaning & tag formatting (`cleaning.py`):**
   - Strip video boilerplate for the ID3 `Title` (`TIT2`) tag: `(Official Video)`, `[Official Music Video]`, `(Official Audio)`, `(Lyric Video)`, `[Lyrics]`, `(HD)`, `(HQ)`, `(4K)`, `[NCS Release]`, `Full Song`, etc.
   - **Preserve version qualifiers in ID3 `Title`:** `(Remix)`, `(Extended Mix)`, `(Live)`, `(Cover)`, `(Acoustic)`, `(Mashup)`, `(Slowed)`, `(Instrumental)`, `(Gamerip)`, `(Unreleased)`.
   - Extract featured artists (`ft.`, `feat.`, `featuring`) from the title and merge them into the **ID3 `Artist` (`TPE1`) tag** (e.g., `Pitbull, Christina Aguilera`), keeping `Title` (`TIT2`) as the clean song name only.
   - If an artist is confidently identified, strip redundant leading `"Artist - "` from `Title` (`TIT2`).
3. **Catalog scoring & guardrails (`enrich.py`):**
   - **Duration guard:** The duration gap lowers the score proportionally (up to −0.25 at the limit, plus a smaller drop in the duration component) so near-exact lengths are auto-accepted and large gaps drift into review. Candidates whose length differs by more than `duration_tolerance_sec` (default `60.0s`, since music videos often have intros/outros) are rejected when both durations exist.
   - **Version-qualifier guard:** Penalize/reject matching a track tagged `(Remix)`, `(Live)`, `(Cover)`, or `(Mashup)` against a standard studio recording that lacks that qualifier (and vice versa).
   - **AcoustID (optional):** When `fpcalc` is on PATH and `acoustid_api_key` is set, fingerprint local-only or low-text-confidence MP3s to resolve `mb_recording_id` directly.
4. **Fallbacks when no canonical match meets the threshold:**
   - **Artist / Title:** YouTube structured `artist`/`track` → cleanly parsed `"Artist - Title"` → leave `Artist` blank (`""`, never `"Unknown Artist"` or a random re-uploader channel name) and keep cleaned title.
   - **Album:** Leave `Album` (`TALB`) blank when unknown (prevents Android players from grouping unrelated songs under a fake album).
   - **Genres (`TCON`):** Collect YouTube genres first, then append distinct genres from an accepted MusicBrainz recording match; preserve existing ID3 genres and avoid applying genres from an unaccepted review candidate.
   - **Cover Art (`APIC`):** MusicBrainz Cover Art Archive front cover → fallback to YouTube thumbnail **center-cropped to a 1:1 square JPEG** using `Pillow` → keep existing art (or none) for local MP3s.
5. **Tag locking & review notifications:**
   - Accepting/editing via `review` or `tag` sets `tags_locked = 1` so future `sync` or `enrich` runs never overwrite manual curation.
   - **User notification:** Whenever `sync`, `add`, or `enrich` places any track into `pending_review`, display a prominent Rich summary notice (e.g., `"3 track(s) need metadata review — run 'playlist-sync review'"`) and surface the pending count in `status`.

---

## 5. Sync, Edge Cases & Ordering Engine

### Execution Flow (`sync.py`)
1. **Acquire & verify workspace:** Locate library DB, verify `ffmpeg` and `yt_dlp` module availability (`sys.executable -m yt_dlp`).
2. **Reconcile disk (`Songs/`) ↔ SQLite BEFORE fetching YouTube:**
   - Ignore non-`.mp3` files and hidden files (`.playlist_sync.db`, `.stignore`, `.tmp_*`).
   - **Self-heal by `TXXX:youtube_id`:** If an MP3 was manually renamed on disk, match via embedded `TXXX:youtube_id` and update `file_path` in SQLite instead of treating it as deleted + new.
   - **Deleted on disk:** Any `active` or `orphaned` track whose `file_path` is missing on disk is marked `status = 'removed'` (`removed_at = today`, `position = NULL`). Its `youtube_id` stays in SQLite so future syncs **never re-download** it.
   - **Dropped into `Songs/` via Explorer:** Any untracked `.mp3` is adopted as `source = 'manual', status = 'active'`, sorted deterministically by `(file_mtime, filename)`, appended at the end (anchored behind the last YouTube track), stamped with `TXXX:source=manual`, and queued/run through enrichment.
3. **Fetch YouTube playlist once (`youtube.py`):**
   - Run `yt-dlp --flat-playlist -J` (no `1-2000` limit; UTF-8 decoding; deduplicate repeated `youtube_id`s preserving order; reverse so oldest = index `0`).
   - **Aborted/truncated fetch guard:** If `yt-dlp` returns non-zero or returns `0` entries when active YouTube tracks exist (or drops >50% of active tracks unexpectedly without `--force-orphan`), abort safely before orphaning anything.
4. **Reconcile YouTube ↔ SQLite:**
   - Skip entries whose `youtube_id` is in `status = 'removed'` (ignored).
   - **Temporary YouTube removal → `orphaned`:** Active YouTube tracks missing from the playlist (or turned `[Private video]`/`[Deleted video]`) transition to `status = 'orphaned'` while keeping their `file_path`, tags, `youtube_id`, and `anchor_youtube_id` (so they stay in place instead of jumping to the end!).
   - **Restored video:** Previously `orphaned` tracks whose `youtube_id` reappears flip back to `status = 'active'` in place **without** re-downloading or overwriting tags.
   - **Re-upload warning:** Before downloading a new `youtube_id`, check title + duration against `orphaned` tracks and warn if a likely replacement already exists locally.
   - **Incremental downloads:** Fetch single-video metadata JSON (`--dump-json`), download audio into a temporary staging folder inside `.playlist_sync_tmp/` (auto-cleaned on error/Ctrl+C), run enrichment + ID3 tagging, move into `Songs/`, and **commit to SQLite after each song** so crashes or Ctrl+C never lose completed downloads.
5. **Recompute positions & write `MasterPlaylist.m3u8` (`playlist.py`):**
   - Order active `youtube` tracks by YouTube playlist order (bottom/oldest → top/newest).
   - Re-insert `manual` and `orphaned` tracks behind their `anchor_youtube_id` (preserving relative order for tracks sharing an anchor).
   - Atomically write `Songs/MasterPlaylist.m3u8` (`#EXTM3U`, `#EXTINF:<int_dur>,<Artist - Title or Title>`, relative `/` paths, UTF-8 without BOM, LF line endings).

---

## 6. Typer CLI, Formatting & Logging (`cli.py`)

Every command works from any directory (resolves via `--library`, `PLAYLIST_SYNC_LIBRARY`, `./.playlist_sync.db`, or saved default library pointer), uses **Rich** for clean tables, color-coded status panels, and progress output, and provides clear **logging** (`--verbose` / `-v` for detailed debug logs + persistent rotating log `.playlist_sync.log` inside `Songs/` ignored by `.stignore`).

| Command | Purpose |
|---|---|
| `init --playlist-url URL --library PATH` | Create new DB + `.stignore` and run initial download/sync |
| `migrate --legacy-metadata PATH [--dry-run]` | One-time migration from [metadata.json](file:///c:/Users/ditta/Documents/playlist_sync/metadata.json) + `00001 - ` files into SQLite, unprefixed filenames, `TXXX:youtube_id` tags, `.stignore`, and `MasterPlaylist.m3u8` |
| `sync [--dry-run] [--yes]` | Full single-pass sync: disk drops/deletes, YouTube updates, downloads, auto-enrichment, `.m3u8` update, review notice |
| `enrich [--limit N] [--only-untagged]` | Resumable batch enrichment for existing/untagged tracks (Ctrl+C safe), notifying if any tracks enter `pending_review` |
| `review` | Interactive Rich prompt to accept, reject, or manually edit `pending_review` MusicBrainz matches |
| `list [--source youtube\|manual\|orphaned\|removed] [--search TEXT] [--review-pending]` | Search/inspect library with 1-based positions, title, artist, album, genres, status, and enrichment state |
| `add FILES... [--after SONG \| --at POS]` | Validate `.mp3`, copy into `Songs/`, enrich, insert at position, rewrite `.m3u8` |
| `move SONG (--to POS \| --after SONG \| --before SONG \| --top \| --bottom)` | Update SQLite position/anchor and rewrite `.m3u8` (warns if moving an active `youtube` track) |
| `tag SONG [--title ...] [--artist ...] [--album ...] [--genre "A, B"] [--art FILE] [--lock/--unlock]` | Manually update ID3 tags + SQLite; `--genre` replaces the genre list and accepts comma-separated values |
| `remove SONG [--delete-file/--keep-ignored] [--yes]` | Delete MP3, mark `removed` (ignored from future YouTube syncs), update `.m3u8` |
| `restore SONG_OR_YT_ID` | Un-ignore a `removed` track (re-enables download on next `sync` or adopts back if file exists) |
| `export TARGET_DIR [--numbered] [--dry-run] [--yes]` | Mirror library + `.m3u8` to a local folder/USB stick (optional `00001 - ` prefixing on export only, `(size, mtime)` fast-check, safe two-phase renames) |
| `status` & `doctor [--fix]` | Summary stats (including pending review count) + health check (missing files, untracked MP3s, broken ID3 tags, `.m3u8` drift, stale temp files) |

---

## 7. Documentation (`README.md`)

Rewrite `README.md` with clear, scannable sections ordered by **most common use cases first**:
1. **Common Everyday Workflows** (Syncing new YouTube songs & Explorer drops, Reviewing flagged metadata matches, Searching/listing tracks, Adding local MP3s, Reordering with `move`, Editing tags with `tag`, Removing/restoring tracks, One-way Syncthing setup for Windows/Linux → Android).
2. **Requirements & Dependencies** (Python 3.10+, `typer`, `rich`, `yt-dlp`, `mutagen`, `pillow`, `requests`, optional `pyacoustid` + `pytest`, plus external binaries `ffmpeg`, `deno`, and optional `fpcalc`).
3. **First-Time Setup & Migration** (`init` for new libraries, `migrate` + `enrich` for existing numbered libraries, Linux migration notes).
4. **Occasional / Advanced Commands** (`export` for USB drives with `--numbered`, `doctor --fix`, `--verbose` logging & `.playlist_sync.log`, `--cookies-from-browser` options).

---

## 8. One-Time Migration Plan for `C:\Users\ditta\Documents\Songs`

1. Keep a backup copy of [metadata.json](file:///c:/Users/ditta/Documents/playlist_sync/metadata.json) (`metadata.json.bak`) before mutating anything.
2. Run `playlist-sync migrate --legacy-metadata metadata.json --dry-run` to preview all 715 filename unprefixing actions and verify zero collisions.
3. Execute `playlist-sync migrate --legacy-metadata metadata.json`:
   - Writes `Songs/.playlist_sync.db` (storing `anchor_youtube_id` for all 20 manual tracks based on their current positions)
   - Strips `00001 - ` prefixes from the 715 MP3s (two-phase/collision-safe rename, keeping original filenames intact)
   - Embeds `TXXX:youtube_id` and `TXXX:source` on all 715 files + reads `mutagen` duration and existing ID3 genres into SQLite
   - Creates `Songs/.stignore` (ignoring `.playlist_sync.db*`, `.playlist_sync.log*`, and `.playlist_sync_tmp/`) and `Songs/MasterPlaylist.m3u8`
4. Run `playlist-sync doctor` to verify all 715 files and `.m3u8` entries match 1:1.
5. Run `playlist-sync enrich --limit 100` in batches at your convenience to populate `Artist`, `Title`, `Album`, genres, and `Cover Art`, followed by `playlist-sync review` for any flagged uncertain matches.
6. Point Syncthing at `C:\Users\ditta\Documents\Songs` (**Send Only**) → Android Music folder (**Receive Only**).

---

## 9. Offline Verification & `pytest` Test Plan

All external dependencies (`yt-dlp`, MusicBrainz HTTP, Cover Art Archive, `fpcalc`) are mocked in tests using `tmp_path` + real `mutagen` ID3 frames + real SQLite DBs:
- `test_cleaning.py`: Filesystem sanitization preserving original downloaded names (special/illegal char removal only), plus ID3 string cleaning (`Official Video`/`Lyrics` stripping, preservation of `(Remix)`/`(Live)`/`(Mashup)`/`(Gamerip)`, `Artist - Title` splitting, `feat.` extraction to artist list, duplicate artist removal).
- `test_enrich.py`: Scoring math, duration mismatch veto, remix-vs-studio mismatch guard, threshold routing (`auto_tagged` vs `pending_review` vs `fallback_only`), genre union/deduplication and ID3 multi-value round trips, `tags_locked` protection, `Pillow` 1:1 square center-crop fallback, review notification flags.
- `test_sync.py`: Explorer drop auto-adoption (`mtime` order), Explorer delete → `removed`/ignored (never re-downloaded), temporary YouTube removal → `orphaned` in place → reactivation in place, partial fetch abort safety, incremental DB commit on mid-sync failure.
- `test_playlist_and_export.py`: Oldest-first `.m3u8` format (`#EXTM3U`, `#EXTINF`, `/` relative paths, UTF-8, LF), `export --numbered` collision-free two-phase renaming and `(size, mtime)` skip fast-path.
- `test_migrate.py`: End-to-end migration from a mock legacy `metadata.json` + numbered `.mp3` files into SQLite + unprefixed files + `TXXX:youtube_id`, including importing existing ID3 genres.
- `test_cli.py`: Typer `CliRunner` smoke tests for `init`, `sync`, `list`, `add`, `move`, manual genre replacement via `tag`, `remove`, `restore`, `review`, `doctor`, `export`.

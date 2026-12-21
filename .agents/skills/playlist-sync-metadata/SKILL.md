---
name: playlist-sync-metadata
description: >-
  Safely update MP3 ID3 metadata (genres, title, artist, album, year) in a
  playlist_sync library while keeping .playlist_sync.db, MP3 tags, and
  MasterPlaylist.m3u8 in 1:1 sync.
---

# Updating `playlist_sync` Metadata

Follow this procedure when bulk-updating or fixing MP3 metadata in a `playlist_sync` library (for example `c:\Users\ditta\Documents\Songs`).

## 1. Inspect the database & files (read-only first)
- Open `<library>/.playlist_sync.db` and query `tracks WHERE status != 'removed'`.
- Use `read_mp3_info(filepath)` from `src/playlist_sync/tagging.py` to confirm MP3 ID3 tags and SQLite are in sync before editing.
- Check `enrichment_candidates` for `status = 'pending'` if you need to know whether review items exist.

## 2. Normalize & validate values
- Keep genres in consistent Title Case (preserving acronyms like `EDM`, `R&B`, `J-Pop`, `UK Garage`) and deduplicate case-insensitively.
- For `title`/`artist` fixes, cross-check `file_path` and `raw_yt_title` against `artist` and `title` (especially when `enrichment_source = 'acoustid'`) to catch false fingerprint matches.

## 3. Update MP3 ID3 tags
- Use `write_mp3_tags(mp3_path, ...)` from `src/playlist_sync/tagging.py`, passing **only** the fields being changed (`genres=...`, `title=...`, `artist=...`, `album=...`, `release_year=...`).
- Leave `clear_blank_standard=False` (the default) so untouched frames—especially `APIC` cover art, `TXXX:youtube_id`, and `TXXX:source`—are preserved.

## 4. Update SQLite (`.playlist_sync.db`)
- Update the corresponding columns on `tracks` (`genres` as a JSON array string, `title`, `artist`, `album`, `release_year`).
- Update `enrichment_provenance` JSON (`fields["genres"] = ["manual"]`, etc.) and set `enrichment_source = 'manual'` when replacing wrong auto-matched metadata.
- Set `tags_locked = 1` only if you want to prevent future `playlist-sync enrich` / `sync` runs from overwriting those tracks.

## 5. Regenerate `MasterPlaylist.m3u8` (when `title`, `artist`, or `duration_sec` changes)
- Call `write_m3u8(db)` from `src/playlist_sync/playlist.py` (it atomically writes `#EXTINF:{duration},{artist} - {title}` and relative forward-slash filenames for `active` and `orphaned` tracks).
- Skip this step if you only changed `genres`, `album`, `release_year`, or `tags_locked`, since `MasterPlaylist.m3u8` does not store them.

## 6. Verify 1:1 consistency
- Re-read every modified MP3 with `read_mp3_info()` and confirm zero mismatches against `.playlist_sync.db`.
- If `MasterPlaylist.m3u8` was regenerated, compare its contents against `build_m3u8_content(db.list_tracks(statuses=("active", "orphaned")))` to confirm an exact match.

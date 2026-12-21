"""Single-pass sync engine reconciling Songs/ disk state, YouTube playlist, and SQLite."""

from __future__ import annotations

import difflib
import logging
import os
import shutil
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Optional

from playlist_sync.cleaning import (
    clean_artist_and_title,
    format_artist_tag,
    normalize_for_matching,
    sanitize_filename,
    unique_filename,
)
from playlist_sync.config import TEMP_DIRNAME, ensure_stignore
from playlist_sync.db import LibraryDB
from playlist_sync.enrich import (
    ACOUSTID_CIRCUIT_BREAKER_THRESHOLD,
    MB_CIRCUIT_BREAKER_THRESHOLD,
    AcoustIDSetupError,
    _CircuitBreaker,
    finalize_enrichment_contexts,
    prepare_enrichment_context,
    validate_acoustid_setup,
)
from playlist_sync.playlist import compute_ordered_track_ids, refresh_anchors, write_m3u8
from playlist_sync.tagging import read_mp3_info, write_mp3_tags
from playlist_sync.youtube import cleanup_staging_artifacts, download_audio, fetch_playlist

logger = logging.getLogger("playlist_sync.sync")


@dataclass
class SyncPlan:
    playlist_entries: list[dict[str, Any]] = field(default_factory=list)
    renamed_on_disk: list[tuple[int, str, str]] = field(default_factory=list)  # (id, old, new)
    disk_removed: list[dict[str, Any]] = field(default_factory=list)
    to_adopt: list[dict[str, Any]] = field(default_factory=list)  # {rel_path, mtime, info}
    to_orphan: list[dict[str, Any]] = field(default_factory=list)
    to_reactivate: list[dict[str, Any]] = field(default_factory=list)
    to_download: list[dict[str, Any]] = field(default_factory=list)
    reupload_warnings: list[tuple[str, str]] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        return bool(
            self.renamed_on_disk
            or self.disk_removed
            or self.to_adopt
            or self.to_orphan
            or self.to_reactivate
            or self.to_download
        )


@dataclass
class SyncResult:
    added: list[str] = field(default_factory=list)
    adopted: list[str] = field(default_factory=list)
    orphaned: list[str] = field(default_factory=list)
    reactivated: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    renamed_on_disk: list[str] = field(default_factory=list)
    pending_review_count: int = 0
    errors: list[str] = field(default_factory=list)


def _scan_disk_mp3s(library_path: Path) -> dict[str, Path]:
    """Return {lowercase_name: Path} for top-level non-hidden .mp3 files in library_path."""
    found: dict[str, Path] = {}
    if not library_path.exists():
        return found
    for entry in sorted(library_path.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_file():
            continue
        if entry.name.startswith(".") or entry.name.startswith("__"):
            continue
        if entry.suffix.lower() != ".mp3":
            continue
        found[entry.name.lower()] = entry
    return found


def prepare_sync_plan(
    db: LibraryDB,
    *,
    force_orphan: bool = False,
    skip_youtube: bool = False,
) -> SyncPlan:
    """Compute a complete disk + YouTube sync plan with a single YouTube fetch."""
    plan = SyncPlan()
    disk_mp3s = _scan_disk_mp3s(db.library_path)
    tracked = db.list_tracks(statuses=("active", "orphaned"))

    matched_disk_keys: set[str] = set()
    missing_tracks: list[dict[str, Any]] = []

    for track in tracked:
        rel = (track.get("file_path") or "").replace("\\", "/")
        key = rel.lower()
        if key and key in disk_mp3s:
            matched_disk_keys.add(key)
        else:
            missing_tracks.append(track)

    # Index unmatched disk files by embedded TXXX:youtube_id for self-healing renames
    unmatched_by_yt: dict[str, tuple[str, Path, dict[str, Any]]] = {}
    unmatched_info: dict[str, dict[str, Any]] = {}
    for key, path in disk_mp3s.items():
        if key in matched_disk_keys:
            continue
        info = read_mp3_info(path)
        unmatched_info[key] = info
        if info.get("youtube_id"):
            unmatched_by_yt[info["youtube_id"]] = (key, path, info)

    surviving_track_ids: set[int] = {t["id"] for t in tracked}
    for track in missing_tracks:
        vid = track.get("youtube_id")
        if vid and vid in unmatched_by_yt:
            key, path, _info = unmatched_by_yt.pop(vid)
            matched_disk_keys.add(key)
            plan.renamed_on_disk.append((track["id"], track.get("file_path") or "", path.name))
        else:
            plan.disk_removed.append(track)
            surviving_track_ids.discard(track["id"])

    # Any remaining unmatched MP3s on disk are new Explorer drops to adopt
    drops: list[tuple[float, str, Path, dict[str, Any]]] = []
    for key, path in disk_mp3s.items():
        if key in matched_disk_keys:
            continue
        stat = path.stat()
        drops.append((stat.st_mtime, path.name.lower(), path, unmatched_info[key]))

    drops.sort(key=lambda item: (item[0], item[1]))
    for mtime, _lname, path, info in drops:
        plan.to_adopt.append({"path": path, "rel_path": path.name, "mtime": mtime, "info": info})

    if skip_youtube:
        return plan

    playlist_url = db.get_setting("playlist_url")
    if not playlist_url:
        raise RuntimeError("No playlist_url configured in library settings.")
    cookies_browser = db.get_setting("cookies_browser", "firefox")

    entries = fetch_playlist(playlist_url, cookies_browser=cookies_browser)
    entries.reverse()  # bottom/oldest -> index 0; top/newest -> index -1
    plan.playlist_entries = entries

    # Guard against partial/broken YouTube fetches mass-orphaning valid songs
    surviving_active_yt = [
        t for t in tracked
        if t["id"] in surviving_track_ids and t["source"] == "youtube" and t["status"] == "active"
    ]
    if surviving_active_yt and not force_orphan:
        if len(entries) == 0 or (
            len(surviving_active_yt) >= 5 and len(entries) < len(surviving_active_yt) * 0.4
        ):
            raise RuntimeError(
                f"Playlist fetch returned only {len(entries)} entries compared to "
                f"{len(surviving_active_yt)} active YouTube tracks. Aborting to avoid mass-orphaning "
                "(re-run with --force-orphan if intentional)."
            )

    playlist_id_set = {e["id"] for e in entries}
    all_rows_by_yt: dict[str, dict[str, Any]] = {}
    for row in db.list_tracks(statuses=("active", "orphaned", "removed")):
        if row.get("youtube_id"):
            all_rows_by_yt[row["youtube_id"]] = row

    disk_removed_ids = {t["id"] for t in plan.disk_removed}
    orphaned_candidates: list[dict[str, Any]] = []

    for track in tracked:
        if track["id"] in disk_removed_ids:
            continue
        vid = track.get("youtube_id")
        if not vid:
            continue
        if track["source"] == "youtube" and track["status"] == "active" and vid not in playlist_id_set:
            plan.to_orphan.append(track)
            orphaned_candidates.append(track)
        elif track["status"] == "orphaned":
            if vid in playlist_id_set:
                plan.to_reactivate.append(track)
            else:
                orphaned_candidates.append(track)

    adopted_yt_ids = {
        d["info"]["youtube_id"] for d in plan.to_adopt if d["info"].get("youtube_id")
    }

    for entry in entries:
        vid = entry["id"]
        if vid in adopted_yt_ids:
            continue
        existing = all_rows_by_yt.get(vid)
        if existing is not None:
            # Skip removed/ignored tracks and active/orphaned tracks
            continue
        plan.to_download.append(entry)
        match = _find_similar_orphaned(entry, orphaned_candidates)
        if match is not None:
            plan.reupload_warnings.append((entry["title"], match.get("title") or match.get("file_path") or ""))

    return plan


def _find_similar_orphaned(
    entry: dict[str, Any], orphaned: list[dict[str, Any]]
) -> Optional[dict[str, Any]]:
    needle = normalize_for_matching(clean_artist_and_title(entry["title"]).title)
    if not needle:
        return None
    dur = entry.get("duration")
    for track in orphaned:
        cand_title = track.get("title") or Path(track.get("file_path") or "").stem
        hay = normalize_for_matching(cand_title)
        if not hay:
            continue
        ratio = difflib.SequenceMatcher(None, needle, hay).ratio()
        if ratio >= 0.82:
            t_dur = track.get("duration_sec")
            if dur is not None and t_dur is not None and abs(dur - t_dur) > 8.0:
                continue
            return track
    return None


def execute_sync_plan(
    db: LibraryDB,
    plan: SyncPlan,
    *,
    enrich_new: bool = True,
    use_gemini: bool = True,
    force_review: bool = False,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> SyncResult:
    """Apply a computed SyncPlan incrementally to disk and SQLite."""
    started_at = datetime.now().isoformat(timespec="seconds")
    today = date.today().isoformat()
    result = SyncResult()
    enrichment_contexts: list[Any] = []

    ensure_stignore(db.library_path)
    if enrich_new:
        validate_acoustid_setup(db.get_setting("acoustid_api_key", "") or "")
    cookies_browser = db.get_setting("cookies_browser", "firefox")
    staging_dir = db.library_path / TEMP_DIRNAME
    mb_breaker = _CircuitBreaker("MusicBrainz", MB_CIRCUIT_BREAKER_THRESHOLD)
    acoustid_breaker = _CircuitBreaker("AcoustID", ACOUSTID_CIRCUIT_BREAKER_THRESHOLD)

    try:
        with db.transaction():
            for track_id, old_name, new_name in plan.renamed_on_disk:
                db.update_track(track_id, file_path=new_name)
                result.renamed_on_disk.append(f"{old_name} -> {new_name}")

            for track in plan.disk_removed:
                db.update_track(
                    track["id"],
                    status="removed",
                    position=None,
                    file_path=None,
                    removed_at=today,
                )
                result.removed.append(track.get("title") or f"#{track['id']}")

            # Compute preceding surviving active YouTube anchor for each newly orphaned track
            orphan_ids = {t["id"] for t in plan.to_orphan}
            removed_ids = {t["id"] for t in plan.disk_removed}
            last_surviving_yt: Optional[str] = None
            orphan_anchors: dict[int, Optional[str]] = {}
            for row in db.list_tracks(statuses=("active", "orphaned")):
                if row["id"] in removed_ids:
                    continue
                if row["id"] in orphan_ids:
                    orphan_anchors[row["id"]] = last_surviving_yt
                elif row["source"] == "youtube" and row["status"] == "active" and row.get("youtube_id"):
                    last_surviving_yt = row["youtube_id"]

            for track in plan.to_orphan:
                db.update_track(
                    track["id"],
                    status="orphaned",
                    orphaned_at=today,
                    anchor_youtube_id=orphan_anchors.get(track["id"]),
                )
                result.orphaned.append(track.get("title") or Path(track["file_path"]).stem)

            for track in plan.to_reactivate:
                db.update_track(
                    track["id"],
                    status="active",
                    orphaned_at=None,
                    last_seen_at=today,
                )
                result.reactivated.append(track.get("title") or Path(track["file_path"]).stem)

        # Adopt new Explorer MP3 drops (commit each individually so progress isn't lost)
        adopted_ids: list[int] = []
        for drop in plan.to_adopt:
            path: Path = drop["path"]
            info: dict[str, Any] = drop["info"]
            yt_id = info.get("youtube_id")
            parsed = clean_artist_and_title(
                info.get("title") or path.stem,
                known_artist=info.get("artist"),
            )
            artist_str = format_artist_tag(parsed.artists) or None

            existing_removed = db.get_by_youtube_id(yt_id) if yt_id else None
            with db.transaction():
                if existing_removed and existing_removed["status"] == "removed":
                    track_id = existing_removed["id"]
                    db.update_track(
                        track_id,
                        file_path=drop["rel_path"],
                        status="active",
                        removed_at=None,
                        duration_sec=info.get("duration_sec"),
                        genres=info.get("genres"),
                        position=db.next_position(),
                    )
                else:
                    track_id = db.insert_track(
                        youtube_id=yt_id,
                        file_path=drop["rel_path"],
                        source="youtube" if yt_id else "manual",
                        status="active",
                        position=db.next_position(),
                        title=parsed.title,
                        artist=artist_str,
                        album=info.get("album"),
                        genres=info.get("genres"),
                        release_year=info.get("release_year"),
                        duration_sec=info.get("duration_sec"),
                        enrichment_status="pending",
                        added_date=today,
                    )
                    if not yt_id:
                        write_mp3_tags(path, source="manual")
                        adopted_ids.append(track_id)

            if enrich_new:
                track_row = db.get_track(track_id)
                if track_row:
                    try:
                        ctx = prepare_enrichment_context(
                            db,
                            track_row,
                            mb_breaker=mb_breaker,
                            acoustid_breaker=acoustid_breaker,
                        )
                        if ctx is not None:
                            enrichment_contexts.append(ctx)
                    except AcoustIDSetupError:
                        raise
                    except Exception as exc:
                        logger.warning("Enrichment failed for adopted file '%s': %s", path.name, exc)

            result.adopted.append(path.name)

        # Download new YouTube songs one-by-one, committing after each success
        total_dl = len(plan.to_download)
        taken_lower = db.all_file_paths_lower()

        for idx, entry in enumerate(plan.to_download, start=1):
            vid = entry["id"]
            display_title = entry["title"]
            if progress_cb:
                progress_cb(idx, total_dl, display_title)

            try:
                staged_mp3, yt_meta = download_audio(
                    vid, staging_dir, cookies_browser=cookies_browser
                )
                raw_name = yt_meta.get("title") or display_title
                target_name = unique_filename(
                    db.library_path,
                    sanitize_filename(raw_name),
                    youtube_id=vid,
                    taken_lower=taken_lower,
                )
                target_path = db.library_path / target_name
                shutil.move(str(staged_mp3), str(target_path))
                taken_lower.add(target_name.lower())

                mp3_info = read_mp3_info(target_path)
                dur = yt_meta.get("duration") or mp3_info.get("duration_sec")

                with db.transaction():
                    track_id = db.insert_track(
                        youtube_id=vid,
                        file_path=target_name,
                        source="youtube",
                        status="active",
                        position=db.next_position(),
                        title=sanitize_filename(raw_name),
                        duration_sec=dur,
                        raw_yt_title=yt_meta.get("title") or display_title,
                        raw_yt_uploader=yt_meta.get("uploader"),
                        raw_yt_thumbnail=yt_meta.get("thumbnail"),
                        genres=yt_meta.get("genres"),
                        enrichment_status="pending",
                        added_date=today,
                        last_seen_at=today,
                    )

                write_mp3_tags(
                    target_path,
                    youtube_id=vid,
                    source="youtube",
                    genres=yt_meta.get("genres"),
                )
                if enrich_new:
                    track_row = db.get_track(track_id)
                    if track_row:
                        try:
                            ctx = prepare_enrichment_context(
                                db,
                                track_row,
                                yt_meta=yt_meta,
                                mb_breaker=mb_breaker,
                                acoustid_breaker=acoustid_breaker,
                            )
                            if ctx is not None:
                                enrichment_contexts.append(ctx)
                        except AcoustIDSetupError:
                            raise
                        except Exception as exc:
                            logger.warning("Enrichment failed for %s: %s", vid, exc)

                result.added.append(target_name)
            except Exception as exc:
                cleanup_staging_artifacts(staging_dir, vid)
                msg = f"{display_title} (https://youtu.be/{vid}): {exc}"
                logger.error("Download error: %s", msg)
                result.errors.append(msg)

        # Resolve all newly adopted/downloaded tracks together, batching any Gemini calls
        if enrichment_contexts:
            statuses = finalize_enrichment_contexts(
                db,
                enrichment_contexts,
                use_gemini=use_gemini,
                force_review=force_review,
            )
            result.pending_review_count += sum(
                1 for s in statuses.values() if s == "pending_review"
            )

    finally:
        # Clean staging directory if empty
        if staging_dir.exists():
            try:
                if not any(staging_dir.iterdir()):
                    staging_dir.rmdir()
            except OSError:
                pass

        # Recompute canonical order (YouTube playlist order + anchored manual/orphaned)
        if plan.playlist_entries:
            if adopted_ids:
                active_yt_ids = {
                    t["youtube_id"]
                    for t in db.list_tracks(statuses=("active",), source="youtube")
                    if t.get("youtube_id")
                }
                last_yt_id = next(
                    (e["id"] for e in reversed(plan.playlist_entries) if e["id"] in active_yt_ids),
                    None,
                )
                with db.transaction():
                    for aid in adopted_ids:
                        db.update_track(aid, anchor_youtube_id=last_yt_id)
            _apply_playlist_ordering(db, plan.playlist_entries)
        else:
            with db.transaction():
                refresh_anchors(db)

        write_m3u8(db)

        finished_at = datetime.now().isoformat(timespec="seconds")
        with db.transaction():
            db.record_sync_run(
                started_at,
                finished_at,
                added=len(result.added),
                orphaned=len(result.orphaned),
                reactivated=len(result.reactivated),
                adopted=len(result.adopted),
                removed=len(result.removed),
                errors=len(result.errors),
            )

    return result


def _apply_playlist_ordering(db: LibraryDB, playlist_entries: list[dict[str, Any]]) -> None:
    """Order active YouTube tracks by YouTube playlist order while keeping anchored tracks in place."""
    all_live = db.list_tracks(statuses=("active", "orphaned"))
    active_yt_by_id: dict[str, dict[str, Any]] = {}
    anchored: list[dict[str, Any]] = []

    for t in all_live:
        if t["source"] == "youtube" and t["status"] == "active" and t.get("youtube_id"):
            active_yt_by_id[t["youtube_id"]] = t
        else:
            anchored.append(t)

    yt_ordered: list[dict[str, Any]] = []
    seen_yt: set[str] = set()
    for entry in playlist_entries:
        vid = entry["id"]
        if vid in active_yt_by_id and vid not in seen_yt:
            yt_ordered.append(active_yt_by_id[vid])
            seen_yt.add(vid)

    # Preserve any active YouTube track not yet in entries (safety fallback)
    for vid, t in active_yt_by_id.items():
        if vid not in seen_yt:
            yt_ordered.append(t)

    ordered_ids = compute_ordered_track_ids(yt_ordered, anchored)
    with db.transaction():
        db.set_positions(ordered_ids)
        refresh_anchors(db)

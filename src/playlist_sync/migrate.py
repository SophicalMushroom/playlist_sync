"""One-time migration from legacy metadata.json + numbered MP3s to SQLite + MasterPlaylist.m3u8."""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Optional

from playlist_sync.cleaning import sanitize_filename, strip_legacy_prefix, unique_filename
from playlist_sync.config import DB_FILENAME, ensure_stignore, save_default_library
from playlist_sync.db import LibraryDB
from playlist_sync.playlist import refresh_anchors, write_m3u8
from playlist_sync.tagging import read_mp3_info, write_mp3_tags


@dataclass
class MigrationPlan:
    playlist_url: str
    library_path: Path
    renames: list[tuple[str, str]] = field(default_factory=list)  # (old_name, new_name)
    entries: list[dict[str, Any]] = field(default_factory=list)
    missing_on_disk: list[str] = field(default_factory=list)
    extra_on_disk: list[str] = field(default_factory=list)


def _find_legacy_file(
    disk_files: list[str], title: str, preferred_index: int
) -> Optional[str]:
    """Locate the existing MP3 on disk matching a legacy metadata.json song title."""
    exact_pattern = re.compile(
        r"^(?P<num>\d+) - " + re.escape(title) + r"\.mp3$", re.IGNORECASE
    )
    bare_pattern = re.compile(r"^" + re.escape(title) + r"\.mp3$", re.IGNORECASE)

    prefixed_matches: list[tuple[int, str]] = []
    bare_match: Optional[str] = None

    for fname in disk_files:
        m = exact_pattern.match(fname)
        if m:
            prefixed_matches.append((abs(int(m.group("num")) - preferred_index), fname))
        elif bare_pattern.match(fname):
            bare_match = fname

    if prefixed_matches:
        prefixed_matches.sort(key=lambda x: x[0])
        return prefixed_matches[0][1]
    return bare_match


def prepare_migration_plan(
    legacy_metadata_path: Path,
    library_override: Optional[Path] = None,
) -> MigrationPlan:
    """Analyze legacy metadata.json and library_path without mutating files."""
    if not legacy_metadata_path.exists():
        raise FileNotFoundError(f"Legacy metadata file not found: {legacy_metadata_path}")

    raw = json.loads(legacy_metadata_path.read_text(encoding="utf-8"))
    playlist_url = raw.get("playlist_url")
    if not playlist_url:
        raise ValueError("Legacy metadata.json is missing 'playlist_url'.")

    library_path = (
        Path(library_override).expanduser().resolve()
        if library_override is not None
        else Path(raw["library_path"]).expanduser().resolve()
    )
    if not library_path.is_dir():
        raise FileNotFoundError(f"Library directory not found: {library_path}")
    if (library_path / DB_FILENAME).exists():
        raise FileExistsError(f"Library is already migrated ({library_path / DB_FILENAME} exists).")

    disk_files = sorted(
        p.name for p in library_path.iterdir()
        if p.is_file() and p.suffix.lower() == ".mp3"
    )
    available_set = set(disk_files)

    plan = MigrationPlan(playlist_url=playlist_url, library_path=library_path)
    matched_entries: list[dict[str, Any]] = []

    for idx, song in enumerate(raw.get("songs", []), start=1):
        title = song["title"]
        yt_id = song.get("youtube_id")
        source = song.get("source", "youtube" if yt_id else "manual")
        added_date = song.get("added_date") or date.today().isoformat()

        if source == "orphaned":
            db_source = "youtube"
            db_status = "orphaned"
        elif source == "manual":
            db_source = "manual"
            db_status = "active"
        else:
            db_source = "youtube"
            db_status = "active"

        matched_fname = _find_legacy_file(
            [f for f in disk_files if f in available_set], title, idx
        )
        if matched_fname is None:
            plan.missing_on_disk.append(title)
            continue
        available_set.remove(matched_fname)

        matched_entries.append(
            {
                "old_name": matched_fname,
                "youtube_id": yt_id,
                "source": db_source,
                "status": db_status,
                "title": title,
                "added_date": added_date,
                "position": len(matched_entries) + 1,
            }
        )

    plan.extra_on_disk = sorted(available_set)
    reserved_target_lower: set[str] = {f.lower() for f in plan.extra_on_disk}

    for entry in matched_entries:
        matched_fname = entry["old_name"]
        unprefixed_stem = strip_legacy_prefix(Path(matched_fname).stem)
        clean_stem = sanitize_filename(unprefixed_stem)
        target_name = unique_filename(
            Path("__nonexistent__"),  # check strictly against extra_on_disk + reserved targets
            clean_stem,
            youtube_id=entry["youtube_id"],
            taken_lower=reserved_target_lower,
        )
        reserved_target_lower.add(target_name.lower())
        entry["target_name"] = target_name

        if matched_fname != target_name:
            plan.renames.append((matched_fname, target_name))
        plan.entries.append(entry)

    return plan


def execute_migration_plan(
    legacy_metadata_path: Path,
    plan: MigrationPlan,
    *,
    cookies_browser: str = "firefox",
    set_default: bool = True,
) -> dict[str, int]:
    """Execute the migration: backup metadata.json, rename files, build SQLite, tag IDs, write .m3u8."""
    backup_path = legacy_metadata_path.with_suffix(".json.bak")
    if not backup_path.exists():
        shutil.copy2(legacy_metadata_path, backup_path)

    library_path = plan.library_path

    # Two-phase rename for changed filenames with rollback on error
    staged: list[tuple[Path, Path, Path]] = []  # (orig, temp, final)
    try:
        for idx, (old_name, target_name) in enumerate(plan.renames):
            orig_path = library_path / old_name
            tmp_path = library_path / f"__migrate_tmp_{idx:05d}__.mp3"
            final_path = library_path / target_name
            os.rename(orig_path, tmp_path)
            staged.append((orig_path, tmp_path, final_path))

        for _orig, tmp_path, final_path in staged:
            os.rename(tmp_path, final_path)
    except Exception:
        for orig_path, tmp_path, _final in staged:
            if tmp_path.exists() and not orig_path.exists():
                os.rename(tmp_path, orig_path)
        raise

    with LibraryDB.init_new(
        library_path, plan.playlist_url, cookies_browser=cookies_browser
    ) as db:
        with db.transaction():
            for entry in plan.entries:
                mp3_path = library_path / entry["target_name"]
                mp3_info = read_mp3_info(mp3_path)
                db.insert_track(
                    youtube_id=entry["youtube_id"],
                    file_path=entry["target_name"],
                    source=entry["source"],
                    status=entry["status"],
                    position=entry["position"],
                    title=mp3_info.get("title") or entry["title"],
                    artist=mp3_info.get("artist"),
                    album=mp3_info.get("album"),
                    genres=mp3_info.get("genres"),
                    release_year=mp3_info.get("release_year"),
                    duration_sec=mp3_info.get("duration_sec"),
                    raw_yt_title=entry["title"] if entry["source"] == "youtube" else None,
                    enrichment_status="pending",
                    added_date=entry["added_date"],
                )
                write_mp3_tags(
                    mp3_path,
                    youtube_id=entry["youtube_id"],
                    source=entry["source"],
                )
            refresh_anchors(db)

        write_m3u8(db)
        ensure_stignore(library_path)

    if set_default:
        save_default_library(library_path)

    return {
        "migrated": len(plan.entries),
        "renamed": len(plan.renames),
        "missing": len(plan.missing_on_disk),
        "extra": len(plan.extra_on_disk),
    }

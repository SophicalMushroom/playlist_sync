"""Simplified local/USB folder export with safe two-phase renames and mtime fast-path."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from playlist_sync.config import PLAYLIST_FILENAME
from playlist_sync.db import LibraryDB
from playlist_sync.playlist import build_m3u8_content

EXPORT_MANIFEST = ".playlist_sync_export.json"


@dataclass
class ExportPlan:
    to_delete: list[str] = field(default_factory=list)
    to_rename: list[tuple[str, str]] = field(default_factory=list)
    to_copy: list[tuple[Path, str, dict[str, Any]]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    manifest_entries: list[dict[str, Any]] = field(default_factory=list)
    m3u8_content: str = ""

    @property
    def has_changes(self) -> bool:
        return bool(self.to_delete or self.to_rename or self.to_copy)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_manifest(target_dir: Path) -> dict[str, Any]:
    path = target_dir / EXPORT_MANIFEST
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"exported_at": None, "files": []}


def _save_manifest(target_dir: Path, entries: list[dict[str, Any]]) -> None:
    path = target_dir / EXPORT_MANIFEST
    tmp = path.with_suffix(".json.tmp")
    payload = {"exported_at": datetime.now().isoformat(timespec="seconds"), "files": entries}
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _validate_target_root(target_dir: Path) -> None:
    """Ensure the drive/mount point exists without creating directories during dry-run."""
    anchor = Path(target_dir.anchor) if target_dir.anchor else target_dir
    if target_dir.drive and not anchor.exists():
        raise FileNotFoundError(
            f"Target drive '{target_dir.drive}' is not available. Is the USB drive plugged in?"
        )


def prepare_export_plan(
    db: LibraryDB,
    target_dir: Path,
    *,
    numbered: bool = False,
) -> ExportPlan:
    """Compute deletes, renames, copies, and skips without modifying target_dir."""
    _validate_target_root(target_dir)
    tracks = db.list_tracks(statuses=("active", "orphaned"))
    total = len(tracks)
    width = max(5, len(str(total)))

    manifest = _load_manifest(target_dir)
    by_track_id: dict[int, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    for item in manifest.get("files", []):
        if item.get("track_id") is not None:
            by_track_id[int(item["track_id"])] = item
        if item.get("target_name"):
            by_name[item["target_name"].lower()] = item

    plan = ExportPlan()
    used_old_names: set[str] = set()
    filename_override: dict[int, str] = {}

    for idx, track in enumerate(tracks, start=1):
        rel = track.get("file_path")
        if not rel:
            continue
        src_path = db.library_path / rel
        if not src_path.exists():
            continue

        target_name = (
            f"{str(idx).zfill(width)} - {Path(rel).name}" if numbered else Path(rel).name
        )
        filename_override[track["id"]] = target_name

        stat = src_path.stat()
        size = stat.st_size
        mtime_ns = stat.st_mtime_ns

        existing = by_track_id.get(track["id"]) or by_name.get(target_name.lower())
        dest_file = target_dir / target_name

        entry_meta = {
            "track_id": track["id"],
            "youtube_id": track.get("youtube_id"),
            "target_name": target_name,
            "size": size,
            "mtime_ns": mtime_ns,
            "sha256": None,
        }

        if existing is not None:
            old_name = existing["target_name"]
            old_file = target_dir / old_name
            same_size_mtime = (
                existing.get("size") == size and existing.get("mtime_ns") == mtime_ns
            )
            if same_size_mtime:
                entry_meta["sha256"] = existing.get("sha256")
                content_unchanged = True
            elif existing.get("sha256") and dest_file.exists():
                src_hash = _file_sha256(src_path)
                entry_meta["sha256"] = src_hash
                content_unchanged = src_hash == existing.get("sha256")
            else:
                content_unchanged = False

            if old_name == target_name and dest_file.exists() and content_unchanged:
                plan.skipped.append(target_name)
                used_old_names.add(old_name.lower())
            elif old_name != target_name and old_file.exists() and content_unchanged:
                plan.to_rename.append((old_name, target_name))
                used_old_names.add(old_name.lower())
            else:
                if entry_meta["sha256"] is None:
                    entry_meta["sha256"] = _file_sha256(src_path)
                plan.to_copy.append((src_path, target_name, entry_meta))
                if old_name.lower() == target_name.lower():
                    used_old_names.add(old_name.lower())
        else:
            entry_meta["sha256"] = _file_sha256(src_path)
            plan.to_copy.append((src_path, target_name, entry_meta))

        plan.manifest_entries.append(entry_meta)

    target_names_lower = {e["target_name"].lower() for e in plan.manifest_entries}
    for old in manifest.get("files", []):
        old_name = old.get("target_name")
        if old_name and old_name.lower() not in target_names_lower and old_name.lower() not in used_old_names:
            plan.to_delete.append(old_name)

    plan.m3u8_content = build_m3u8_content(tracks, filename_override=filename_override)
    return plan


def execute_export_plan(target_dir: Path, plan: ExportPlan) -> None:
    """Apply deletes -> collision-safe two-phase renames -> copies -> M3U8 + manifest."""
    target_dir.mkdir(parents=True, exist_ok=True)

    # 1. Delete obsolete files first to free target names
    for fname in plan.to_delete:
        p = target_dir / fname
        if p.exists():
            p.unlink()

    # 2. Two-phase temp rename so shifted prefixes (00001 -> 00002) never collide on Windows
    temp_moves: list[tuple[Path, Path]] = []
    for idx, (old_name, new_name) in enumerate(plan.to_rename):
        old_path = target_dir / old_name
        tmp_path = target_dir / f"__export_tmp_{idx:05d}__.mp3"
        if old_path.exists():
            os.rename(old_path, tmp_path)
            temp_moves.append((tmp_path, target_dir / new_name))

    for tmp_path, final_path in temp_moves:
        if final_path.exists():
            final_path.unlink()
        os.rename(tmp_path, final_path)

    # 3. Copy new/updated files
    for src_path, target_name, _meta in plan.to_copy:
        dest = target_dir / target_name
        shutil.copy2(src_path, dest)

    # 4. Write MasterPlaylist.m3u8 and manifest atomically
    m3u_path = target_dir / PLAYLIST_FILENAME
    m3u_tmp = m3u_path.with_suffix(".m3u8.tmp")
    m3u_tmp.write_bytes(plan.m3u8_content.encode("utf-8"))
    os.replace(m3u_tmp, m3u_path)

    _save_manifest(target_dir, plan.manifest_entries)

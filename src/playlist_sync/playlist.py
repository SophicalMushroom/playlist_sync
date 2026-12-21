"""M3U8 playlist generation and anchor-preserving track ordering."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

from playlist_sync.config import PLAYLIST_FILENAME
from playlist_sync.db import LibraryDB


def compute_ordered_track_ids(
    yt_tracks: list[dict[str, Any]],
    anchored_tracks: list[dict[str, Any]],
) -> list[int]:
    """Order active YouTube tracks first, then re-insert manual/orphaned tracks behind their anchors."""
    yt_pos_by_id: dict[str, int] = {}
    ordered: list[dict[str, Any]] = []
    for t in yt_tracks:
        vid = t.get("youtube_id")
        if vid:
            yt_pos_by_id[vid] = len(ordered)
        ordered.append(t)

    if not anchored_tracks:
        return [int(t["id"]) for t in ordered]

    sorted_anchored = sorted(
        anchored_tracks,
        key=lambda t: (t.get("position") if t.get("position") is not None else 10**9, t["id"]),
    )

    placements: list[tuple[int, int, dict[str, Any]]] = []
    for idx, track in enumerate(sorted_anchored):
        anchor_vid = track.get("anchor_youtube_id")
        if anchor_vid and anchor_vid in yt_pos_by_id:
            anchor_idx = yt_pos_by_id[anchor_vid]
        elif anchor_vid is None:
            anchor_idx = -1  # belongs before the first YouTube track
        else:
            # Anchor video was removed/orphaned itself; place at end if unknown
            anchor_idx = len(ordered) - 1 if ordered else -1
        placements.append((anchor_idx, idx, track))

    placements.sort(key=lambda item: (item[0], item[1]))
    result = list(ordered)
    for anchor_idx, _, track in reversed(placements):
        insert_at = anchor_idx + 1
        result.insert(insert_at, track)

    return [int(t["id"]) for t in result]


def refresh_anchors(db: LibraryDB) -> list[int]:
    """Ensure positions are contiguous 1..N and update anchor_youtube_id for manual/orphaned tracks."""
    tracks = db.list_tracks(statuses=("active", "orphaned"))
    ordered_ids = [int(t["id"]) for t in tracks]
    db.set_positions(ordered_ids)

    last_active_yt_id: Optional[str] = None
    for t in tracks:
        if t["source"] == "youtube" and t["status"] == "active" and t.get("youtube_id"):
            last_active_yt_id = t["youtube_id"]
        else:
            if t.get("anchor_youtube_id") != last_active_yt_id:
                db.update_track(t["id"], anchor_youtube_id=last_active_yt_id)
    return ordered_ids


def build_m3u8_content(
    tracks: list[dict[str, Any]],
    filename_override: Optional[dict[int, str]] = None,
) -> str:
    """Render an extended UTF-8 M3U8 playlist with relative forward-slash paths."""
    lines = ["#EXTM3U"]
    for t in tracks:
        rel_path = (filename_override or {}).get(t["id"]) or t.get("file_path")
        if not rel_path:
            continue
        rel_posix = str(rel_path).replace("\\", "/")
        dur = int(round(t["duration_sec"])) if t.get("duration_sec") is not None else -1
        title = (t.get("title") or "").strip() or Path(rel_posix).stem
        artist = (t.get("artist") or "").strip()
        display = f"{artist} - {title}" if artist else title
        lines.append(f"#EXTINF:{dur},{display}")
        lines.append(rel_posix)
    return "\n".join(lines) + "\n"


def write_m3u8(db: LibraryDB, dest_path: Optional[Path] = None) -> Path:
    """Atomically write MasterPlaylist.m3u8 (oldest-first 1..N) in UTF-8 with LF endings."""
    target = dest_path or (db.library_path / PLAYLIST_FILENAME)
    tracks = db.list_tracks(statuses=("active", "orphaned"))
    content = build_m3u8_content(tracks)
    tmp = target.with_suffix(".m3u8.tmp")
    tmp.write_bytes(content.encode("utf-8"))
    os.replace(tmp, target)
    return target

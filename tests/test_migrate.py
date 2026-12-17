"""Tests for one-time migration from legacy metadata.json + numbered MP3s."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from playlist_sync.config import DB_FILENAME, PLAYLIST_FILENAME, STIGNORE_FILENAME
from playlist_sync.db import LibraryDB
from playlist_sync.migrate import execute_migration_plan, prepare_migration_plan
from playlist_sync.tagging import read_mp3_info, write_mp3_tags


def test_migration_unprefixes_files_embeds_ids_and_preserves_anchors(
    tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    lib = tmp_path / "Songs"
    lib.mkdir()
    make_mp3(lib / "00001 - Little Bo Peep.mp3")
    yanni_path = make_mp3(lib / "00002 - Yanni - Aria.mp3")
    write_mp3_tags(yanni_path, genres=["Classical", "Soundtrack"])
    make_mp3(lib / "00003 - Deleted YT Track.mp3")

    legacy_meta = tmp_path / "metadata.json"
    legacy_meta.write_text(
        json.dumps(
            {
                "playlist_url": "https://www.youtube.com/playlist?list=PLLEGACY",
                "library_path": str(lib),
                "devices": {},
                "songs": [
                    {
                        "youtube_id": None,
                        "title": "Little Bo Peep",
                        "source": "manual",
                        "added_date": "2026-07-04",
                    },
                    {
                        "youtube_id": "guRM45nE8L0",
                        "title": "Yanni - Aria",
                        "source": "youtube",
                        "added_date": "2026-07-04",
                    },
                    {
                        "youtube_id": "old999",
                        "title": "Deleted YT Track",
                        "source": "orphaned",
                        "added_date": "2026-07-04",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    plan = prepare_migration_plan(legacy_meta)
    assert len(plan.entries) == 3
    assert len(plan.renames) == 3

    stats = execute_migration_plan(legacy_meta, plan)
    assert stats["migrated"] == 3
    assert (tmp_path / "metadata.json.bak").exists()
    assert (lib / DB_FILENAME).exists()
    assert (lib / PLAYLIST_FILENAME).exists()
    assert (lib / STIGNORE_FILENAME).exists()

    assert (lib / "Little Bo Peep.mp3").exists()
    assert (lib / "Yanni - Aria.mp3").exists()
    assert (lib / "Deleted YT Track.mp3").exists()
    assert not (lib / "00002 - Yanni - Aria.mp3").exists()

    assert read_mp3_info(lib / "Yanni - Aria.mp3")["youtube_id"] == "guRM45nE8L0"
    assert read_mp3_info(lib / "Little Bo Peep.mp3")["source"] == "manual"

    with LibraryDB.open(lib) as db:
        tracks = db.list_tracks(statuses=("active", "orphaned"))
        assert [t["position"] for t in tracks] == [1, 2, 3]
        assert tracks[1]["genres"] == ["Classical", "Soundtrack"]
        assert tracks[0]["anchor_youtube_id"] is None
        assert tracks[2]["status"] == "orphaned"
        assert tracks[2]["anchor_youtube_id"] == "guRM45nE8L0"

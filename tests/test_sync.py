"""Tests for sync engine: drops, deletions, orphaned reactivation, re-upload warnings, partial errors."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch

import pytest

from playlist_sync.db import LibraryDB
from playlist_sync.sync import execute_sync_plan, prepare_sync_plan
from playlist_sync.tagging import read_mp3_info, write_mp3_tags
from conftest import make_mp3_bytes


def test_sync_handles_explorer_drops_deletions_and_self_healed_rename(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    # Seed 2 YouTube tracks: yt1 (to be renamed on disk), yt2 (to be deleted on disk)
    p1 = make_mp3(lib_dir / "Old Name.mp3")
    write_mp3_tags(p1, youtube_id="yt1", source="youtube")
    make_mp3(lib_dir / "Deleted Song.mp3")

    with db.transaction():
        db.insert_track(
            youtube_id="yt1", file_path="Old Name.mp3", source="youtube", status="active", position=1, title="Old Name"
        )
        db.insert_track(
            youtube_id="yt2", file_path="Deleted Song.mp3", source="youtube", status="active", position=2, title="Deleted Song"
        )

    # User renames Old Name.mp3 -> Clean Name.mp3, deletes Deleted Song.mp3, drops 2 new MP3s
    p1.rename(lib_dir / "Clean Name.mp3")
    (lib_dir / "Deleted Song.mp3").unlink()

    drop_a = make_mp3(lib_dir / "Z Drop First.mp3")
    drop_b = make_mp3(lib_dir / "A Drop Second.mp3")
    os.utime(drop_a, (1000, 1000))
    os.utime(drop_b, (2000, 2000))

    # YouTube playlist still has yt1 & yt2 (yt2 must NOT be re-downloaded!) plus new yt3
    fake_playlist = [
        {"id": "yt3", "title": "New YT Track", "duration": 3.1, "uploader": "Channel"},
        {"id": "yt2", "title": "Deleted Song", "duration": 3.1, "uploader": "Channel"},
        {"id": "yt1", "title": "Old Name", "duration": 3.1, "uploader": "Channel"},
    ]

    def _fake_download(vid: str, staging_dir: Path, **_kwargs: Any) -> tuple[Path, dict[str, Any]]:
        staging_dir.mkdir(parents=True, exist_ok=True)
        out = staging_dir / f"{vid}.mp3"
        out.write_bytes(make_mp3_bytes())
        return out, {"id": vid, "title": "New YT Track", "duration": 3.1}

    with patch("playlist_sync.sync.fetch_playlist", return_value=fake_playlist), patch(
        "playlist_sync.sync.download_audio", side_effect=_fake_download
    ):
        plan = prepare_sync_plan(db)
        assert [e["id"] for e in plan.to_download] == ["yt3"]
        assert len(plan.renamed_on_disk) == 1
        assert len(plan.disk_removed) == 1
        assert [d["rel_path"] for d in plan.to_adopt] == ["Z Drop First.mp3", "A Drop Second.mp3"]

        res = execute_sync_plan(db, plan, enrich_new=False)

    assert res.added == ["New YT Track.mp3"]
    assert res.adopted == ["Z Drop First.mp3", "A Drop Second.mp3"]
    assert res.removed == ["Deleted Song"]

    # yt2 stays removed and is NOT re-downloaded on a second sync
    yt2_row = db.get_by_youtube_id("yt2")
    assert yt2_row["status"] == "removed"
    assert not (lib_dir / "Deleted Song.mp3").exists()

    # Check MasterPlaylist.m3u8 ordering: yt1, yt3, Z Drop First, A Drop Second
    m3u_lines = (lib_dir / "MasterPlaylist.m3u8").read_text(encoding="utf-8").splitlines()
    paths = [l for l in m3u_lines if not l.startswith("#")]
    assert paths == [
        "Clean Name.mp3",
        "New YT Track.mp3",
        "Z Drop First.mp3",
        "A Drop Second.mp3",
    ]


def test_sync_preserves_orphaned_position_and_reactivates_in_place(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    for idx, (vid, name) in enumerate([("yt1", "Song 1"), ("yt2", "Song 2"), ("yt3", "Song 3")], start=1):
        p = make_mp3(lib_dir / f"{name}.mp3")
        write_mp3_tags(p, youtube_id=vid, source="youtube")
        with db.transaction():
            db.insert_track(
                youtube_id=vid, file_path=f"{name}.mp3", source="youtube", status="active", position=idx, title=name
            )

    # yt2 disappears temporarily from YouTube (reversed list: top->bottom yt3, yt1)
    playlist_missing_yt2 = [
        {"id": "yt3", "title": "Song 3", "duration": 3.1, "uploader": "Ch"},
        {"id": "yt1", "title": "Song 1", "duration": 3.1, "uploader": "Ch"},
    ]
    with patch("playlist_sync.sync.fetch_playlist", return_value=playlist_missing_yt2):
        plan1 = prepare_sync_plan(db)
        res1 = execute_sync_plan(db, plan1, enrich_new=False)

    assert res1.orphaned == ["Song 2"]
    live1 = db.list_tracks(statuses=("active", "orphaned"))
    assert [t["youtube_id"] for t in live1] == ["yt1", "yt2", "yt3"]
    assert live1[1]["status"] == "orphaned"
    assert live1[1]["anchor_youtube_id"] == "yt1"

    # Later yt2 comes back on YouTube (with a slightly altered YouTube title)
    playlist_restored = [
        {"id": "yt3", "title": "Song 3", "duration": 3.1, "uploader": "Ch"},
        {"id": "yt2", "title": "Song 2 (Remastered)", "duration": 3.1, "uploader": "Ch"},
        {"id": "yt1", "title": "Song 1", "duration": 3.1, "uploader": "Ch"},
    ]
    with patch("playlist_sync.sync.fetch_playlist", return_value=playlist_restored):
        plan2 = prepare_sync_plan(db)
        assert plan2.to_download == []
        res2 = execute_sync_plan(db, plan2, enrich_new=False)

    assert res2.reactivated == ["Song 2"]
    live2 = db.list_tracks(statuses=("active", "orphaned"))
    assert [t["youtube_id"] for t in live2] == ["yt1", "yt2", "yt3"]
    assert live2[1]["status"] == "active"
    assert live2[1]["file_path"] == "Song 2.mp3"


def test_sync_aborts_on_suspicious_empty_fetch(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    make_mp3(lib_dir / "A.mp3")
    with db.transaction():
        db.insert_track(
            youtube_id="yt1", file_path="A.mp3", source="youtube", status="active", position=1, title="A"
        )
    with patch("playlist_sync.sync.fetch_playlist", return_value=[]):
        with pytest.raises(RuntimeError, match="Aborting"):
            prepare_sync_plan(db)


def test_sync_saves_progress_when_one_download_fails(
    db: LibraryDB, lib_dir: Path
) -> None:
    entries = [
        {"id": "yt_bad", "title": "Broken Video", "duration": 3.0, "uploader": "Ch"},
        {"id": "yt_ok", "title": "Good Video", "duration": 3.0, "uploader": "Ch"},
    ]

    def _download(vid: str, staging_dir: Path, **_kwargs: Any) -> tuple[Path, dict[str, Any]]:
        staging_dir.mkdir(parents=True, exist_ok=True)
        if vid == "yt_bad":
            (staging_dir / f"{vid}.part").write_bytes(b"partial")
            raise RuntimeError("Video unavailable")
        out = staging_dir / f"{vid}.mp3"
        out.write_bytes(make_mp3_bytes())
        return out, {"id": vid, "title": "Good Video", "duration": 3.0}

    with patch("playlist_sync.sync.fetch_playlist", return_value=entries), patch(
        "playlist_sync.sync.download_audio", side_effect=_download
    ):
        plan = prepare_sync_plan(db)
        res = execute_sync_plan(db, plan, enrich_new=False)

    assert res.added == ["Good Video.mp3"]
    assert len(res.errors) == 1
    assert db.get_by_youtube_id("yt_ok") is not None
    assert db.get_by_youtube_id("yt_bad") is None
    assert not (lib_dir / ".playlist_sync_tmp").exists()


def test_sync_batches_gemini_calls_across_new_downloads(
    db: LibraryDB, lib_dir: Path
) -> None:
    """Two new YouTube downloads in one sync run resolve via a single batched Gemini call."""
    with db.transaction():
        db.set_setting("gemini_api_key", "fake-key")

    entries = [
        {"id": "yt_a", "title": "Song A", "duration": 3.0, "uploader": "Ch"},
        {"id": "yt_b", "title": "Song B", "duration": 3.0, "uploader": "Ch"},
    ]

    def _download(vid: str, staging_dir: Path, **_kwargs: Any) -> tuple[Path, dict[str, Any]]:
        staging_dir.mkdir(parents=True, exist_ok=True)
        out = staging_dir / f"{vid}.mp3"
        out.write_bytes(make_mp3_bytes())
        title = "Song A" if vid == "yt_a" else "Song B"
        return out, {"id": vid, "title": title, "duration": 3.0}

    calls: list[int] = []

    def _fake_resolve_batches(items: Any, **_kwargs: Any) -> Any:
        from playlist_sync.gemini import GeminiBatchOutcome, GeminiMatchResult

        calls.append(len(items))
        return GeminiBatchOutcome(
            results={
                item.item_id: GeminiMatchResult(item_id=item.item_id, match_status="not_found")
                for item in items
            }
        )

    from unittest.mock import MagicMock

    empty_sess = MagicMock()
    empty_sess.get.return_value = MagicMock(status_code=404, content=b"")
    with patch("playlist_sync.sync.fetch_playlist", return_value=entries), patch(
        "playlist_sync.sync.download_audio", side_effect=_download
    ), patch("playlist_sync.enrich.search_musicbrainz", return_value=[]), patch(
        "playlist_sync.enrich.resolve_batches", side_effect=_fake_resolve_batches
    ), patch("playlist_sync.enrich.requests.Session", return_value=empty_sess):
        plan = prepare_sync_plan(db)
        res = execute_sync_plan(db, plan, enrich_new=True)

    assert sorted(res.added) == ["Song A.mp3", "Song B.mp3"]
    assert calls == [2]  # both unresolved tracks were sent together in one Gemini request
    assert db.get_by_youtube_id("yt_a")["enrichment_status"] == "fallback_only"
    assert db.get_by_youtube_id("yt_b")["enrichment_status"] == "fallback_only"

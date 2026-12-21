"""Tests for M3U8 generation and simplified export (two-phase renames, numbered mode)."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from playlist_sync.db import LibraryDB
from playlist_sync.export import execute_export_plan, prepare_export_plan
from playlist_sync.playlist import write_m3u8


def test_write_m3u8_uses_utf8_lf_and_relative_paths(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    make_mp3(lib_dir / "First.mp3")
    make_mp3(lib_dir / "Second.mp3")
    with db.transaction():
        db.insert_track(
            youtube_id="y1", file_path="First.mp3", source="youtube", status="active", position=1, title="First", artist="Artist A", duration_sec=120.4
        )
        db.insert_track(
            youtube_id=None, file_path="Second.mp3", source="manual", status="active", position=2, title="Second", artist=None, duration_sec=95.0
        )

    m3u = write_m3u8(db)
    raw = m3u.read_bytes()
    assert b"\r\n" not in raw
    text = raw.decode("utf-8")
    assert text == (
        "#EXTM3U\n"
        "#EXTINF:120,Artist A - First\n"
        "First.mp3\n"
        "#EXTINF:95,Second\n"
        "Second.mp3\n"
    )


def test_export_numbered_two_phase_rename_avoids_collision(
    db: LibraryDB, lib_dir: Path, tmp_path: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    make_mp3(lib_dir / "Song A.mp3", frames=100)
    make_mp3(lib_dir / "Song B.mp3", frames=110)
    with db.transaction():
        t1 = db.insert_track(
            youtube_id="y1", file_path="Song A.mp3", source="youtube", status="active", position=1, title="Song A", duration_sec=2.6
        )
        t2 = db.insert_track(
            youtube_id="y2", file_path="Song B.mp3", source="youtube", status="active", position=2, title="Song B", duration_sec=2.8
        )

    usb = tmp_path / "USB"
    plan1 = prepare_export_plan(db, usb, numbered=True)
    execute_export_plan(usb, plan1)

    assert (usb / "00001 - Song A.mp3").exists()
    assert (usb / "00002 - Song B.mp3").exists()

    # Second export without changes skips both files via (size, mtime_ns)
    plan2 = prepare_export_plan(db, usb, numbered=True)
    assert not plan2.has_changes
    assert len(plan2.skipped) == 2

    # Insert a new song at position 1 (shifts 00001->00002 and 00002->00003)
    make_mp3(lib_dir / "New First.mp3", frames=120)
    with db.transaction():
        t0 = db.insert_track(
            youtube_id=None, file_path="New First.mp3", source="manual", status="active", position=None, title="New First", duration_sec=3.1
        )
        db.set_positions([t0, t1, t2])

    plan3 = prepare_export_plan(db, usb, numbered=True)
    execute_export_plan(usb, plan3)

    assert (usb / "00001 - New First.mp3").exists()
    assert (usb / "00002 - Song A.mp3").exists()
    assert (usb / "00003 - Song B.mp3").exists()
    m3u_lines = (usb / "MasterPlaylist.m3u8").read_text(encoding="utf-8").splitlines()
    assert [l for l in m3u_lines if not l.startswith("#")] == [
        "00001 - New First.mp3",
        "00002 - Song A.mp3",
        "00003 - Song B.mp3",
    ]

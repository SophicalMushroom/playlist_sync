"""Tests for the SQLite schema migrations (schema_version 1 -> 2 -> 3 -> 4)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from playlist_sync.db import SCHEMA_SQL, LibraryDB


_V4_COLUMNS = """    enrichment_source     TEXT
                          CHECK (enrichment_source IS NULL OR enrichment_source IN (
                              'musicbrainz', 'acoustid', 'gemini', 'youtube', 'manual', 'existing_tags'
                          )),
    enrichment_provenance TEXT,
"""


def _write_v1_database(db_path: Path) -> int:
    """Create a schema-version-1 database (no 'gemini' provider, no raw_yt_thumbnail, no fallback_retry)."""
    old_schema = (
        SCHEMA_SQL.replace("'youtube', 'gemini'", "'youtube'")
        .replace("raw_yt_uploader       TEXT,\n    raw_yt_thumbnail      TEXT,", "raw_yt_uploader       TEXT,")
        .replace(
            "'fallback_only', 'fallback_retry'",
            "'fallback_only'",
        )
        .replace("    enrichment_error      TEXT,\n", "")
        .replace(_V4_COLUMNS, "")
    )
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.executescript(old_schema)
    conn.execute("INSERT INTO settings(key,value) VALUES ('schema_version','1')")
    conn.execute("INSERT INTO settings(key,value) VALUES ('playlist_url','https://x')")
    conn.execute(
        "INSERT INTO tracks (youtube_id, file_path, source, status, position, genres, added_date) "
        "VALUES ('yt1','a.mp3','youtube','active',1,'[]','2024-01-01')"
    )
    tid = conn.execute("SELECT id FROM tracks").fetchone()[0]
    conn.execute(
        "INSERT INTO enrichment_candidates (track_id, provider, candidate_genres, score, status, created_at) "
        "VALUES (?, 'musicbrainz', '[]', 0.9, 'pending', '2024-01-01')",
        (tid,),
    )
    conn.commit()
    conn.close()
    return tid


def _write_v2_database(db_path: Path) -> int:
    """Create a schema-version-2 database (no fallback_retry status, no enrichment_error column)."""
    old_schema = (
        SCHEMA_SQL.replace(
            "'fallback_only', 'fallback_retry'",
            "'fallback_only'",
        )
        .replace("    enrichment_error      TEXT,\n", "")
        .replace(_V4_COLUMNS, "")
    )
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.executescript(old_schema)
    conn.execute("INSERT INTO settings(key,value) VALUES ('schema_version','2')")
    conn.execute("INSERT INTO settings(key,value) VALUES ('playlist_url','https://x')")
    conn.execute(
        "INSERT INTO tracks (youtube_id, file_path, source, status, position, genres, added_date) "
        "VALUES ('yt1','a.mp3','youtube','active',1,'[]','2024-01-01')"
    )
    tid = conn.execute("SELECT id FROM tracks").fetchone()[0]
    conn.execute(
        "INSERT INTO enrichment_candidates (track_id, provider, candidate_genres, score, status, created_at) "
        "VALUES (?, 'gemini', '[]', 0.5, 'pending', '2024-01-01')",
        (tid,),
    )
    conn.commit()
    conn.close()
    return tid


def _write_v3_database(db_path: Path) -> int:
    """Create a schema-version-3 database (no enrichment_source / enrichment_provenance)."""
    old_schema = SCHEMA_SQL.replace(_V4_COLUMNS, "")
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.executescript(old_schema)
    conn.execute("INSERT INTO settings(key,value) VALUES ('schema_version','3')")
    conn.execute("INSERT INTO settings(key,value) VALUES ('playlist_url','https://x')")
    conn.execute(
        "INSERT INTO tracks (youtube_id, file_path, source, status, position, genres, enrichment_status, added_date) "
        "VALUES ('yt1','a.mp3','youtube','active',1,'[]','reviewed','2024-01-01')"
    )
    tid = conn.execute("SELECT id FROM tracks").fetchone()[0]
    conn.execute(
        "INSERT INTO enrichment_candidates (track_id, provider, candidate_genres, score, status, created_at) "
        "VALUES (?, 'musicbrainz', '[]', 0.9, 'accepted', '2024-01-01')",
        (tid,),
    )
    conn.commit()
    conn.close()
    return tid


def test_open_migrates_v1_database_to_v4(lib_dir: Path) -> None:
    db_path = lib_dir / ".playlist_sync.db"
    tid = _write_v1_database(db_path)

    db = LibraryDB.open(lib_dir)
    try:
        assert db.get_setting("schema_version") == "4"
        assert db.get_setting("gemini_api_key") == ""
        assert db.get_setting("gemini_model")

        cols = [r[1] for r in db.conn.execute("PRAGMA table_info(tracks)").fetchall()]
        assert "raw_yt_thumbnail" in cols
        assert "enrichment_error" in cols

        # Existing rows, statuses, and indexes survive the rebuilds
        candidates = db.conn.execute("SELECT * FROM enrichment_candidates").fetchall()
        assert len(candidates) == 1
        assert candidates[0]["provider"] == "musicbrainz"
        idx_names = {r[1] for r in db.conn.execute("PRAGMA index_list(enrichment_candidates)").fetchall()}
        assert "idx_candidates_track_status" in idx_names
        track_idx_names = {r[1] for r in db.conn.execute("PRAGMA index_list(tracks)").fetchall()}
        assert "idx_tracks_status_pos" in track_idx_names
        assert "idx_tracks_yt_id" in track_idx_names

        # The new CHECK constraints accept 'gemini' and 'fallback_retry'
        db.conn.execute(
            "INSERT INTO enrichment_candidates (track_id, provider, candidate_genres, score, status, created_at) "
            "VALUES (?, 'gemini', '[]', 0.5, 'pending', '2024-01-01')",
            (tid,),
        )
        db.update_track(tid, enrichment_status="fallback_retry", enrichment_error="HTTP 503")
        db.conn.commit()

        # Backups of pre-migration files were created automatically
        assert (lib_dir / ".playlist_sync.db.pre-v2.bak").exists()
        assert (lib_dir / ".playlist_sync.db.pre-v3.bak").exists()
        assert (lib_dir / ".playlist_sync.db.pre-v4.bak").exists()
    finally:
        db.close()


def test_open_migrates_v2_database_to_v4(lib_dir: Path) -> None:
    db_path = lib_dir / ".playlist_sync.db"
    tid = _write_v2_database(db_path)

    with LibraryDB.open(lib_dir) as db:
        assert db.get_setting("schema_version") == "4"
        cols = [r[1] for r in db.conn.execute("PRAGMA table_info(tracks)").fetchall()]
        assert "enrichment_error" in cols
        db.update_track(tid, enrichment_status="fallback_retry", enrichment_error="quota")
        db.conn.commit()
        assert db.get_track(tid)["enrichment_status"] == "fallback_retry"
        assert db.get_track(tid)["enrichment_error"] == "quota"
        assert db.count_stats()["fallback_retry"] == 1
        assert (lib_dir / ".playlist_sync.db.pre-v3.bak").exists()
        # Foreign-keyed child row survived tracks rebuild
        candidates = db.conn.execute("SELECT * FROM enrichment_candidates").fetchall()
        assert len(candidates) == 1


def test_migration_is_idempotent_on_second_open(lib_dir: Path) -> None:
    db_path = lib_dir / ".playlist_sync.db"
    _write_v1_database(db_path)

    with LibraryDB.open(lib_dir) as db:
        assert db.get_setting("schema_version") == "4"

    # Re-opening an already-migrated database is a safe no-op
    with LibraryDB.open(lib_dir) as db2:
        assert db2.get_setting("schema_version") == "4"
        candidates = db2.conn.execute("SELECT * FROM enrichment_candidates").fetchall()
        assert len(candidates) == 1


def test_open_migrates_v3_database_to_v4(lib_dir: Path) -> None:
    db_path = lib_dir / ".playlist_sync.db"
    tid = _write_v3_database(db_path)

    with LibraryDB.open(lib_dir) as db:
        assert db.get_setting("schema_version") == "4"
        cols = [r[1] for r in db.conn.execute("PRAGMA table_info(tracks)").fetchall()]
        assert "enrichment_source" in cols
        assert "enrichment_provenance" in cols
        assert (lib_dir / ".playlist_sync.db.pre-v4.bak").exists()

        # Backfilled from accepted candidate
        track = db.get_track(tid)
        assert track["enrichment_source"] == "musicbrainz"
        assert track["enrichment_provenance"] is None

        prov = {
            "match": "acoustid",
            "providers": ["acoustid", "gemini"],
            "fields": {"title": "acoustid", "artist": "acoustid", "album": "gemini", "year": "gemini", "genres": ["gemini"], "cover": None},
        }
        db.update_track(tid, enrichment_source="acoustid", enrichment_provenance=prov)
        db.conn.commit()
        assert db.get_track(tid)["enrichment_provenance"] == prov


def test_new_libraries_start_at_schema_v4(lib_dir: Path) -> None:
    db = LibraryDB.init_new(lib_dir, "https://www.youtube.com/playlist?list=PLNEW")
    try:
        assert db.get_setting("schema_version") == "4"
        cols = [r[1] for r in db.conn.execute("PRAGMA table_info(tracks)").fetchall()]
        assert "raw_yt_thumbnail" in cols
        assert "enrichment_error" in cols
        assert "enrichment_source" in cols
        assert "enrichment_provenance" in cols
        tid = db.insert_track(
            youtube_id="yt1",
            file_path="a.mp3",
            source="youtube",
            status="active",
            position=1,
            enrichment_status="fallback_retry",
            enrichment_error="transient",
        )
        db.conn.execute(
            "INSERT INTO enrichment_candidates (track_id, provider, candidate_genres, score, status, created_at) "
            "VALUES (?, 'gemini', '[]', 0.5, 'pending', '2024-01-01')",
            (tid,),
        )
        db.conn.commit()
    finally:
        db.close()


def test_find_tracks_supports_position_hash_id_and_id_prefix(lib_dir: Path) -> None:
    with LibraryDB.init_new(lib_dir, "https://www.youtube.com/playlist?list=PLFIND") as db:
        with db.transaction():
            tid1 = db.insert_track(
                youtube_id="yt1",
                file_path="First.mp3",
                source="youtube",
                status="active",
                position=2,
                title="First Song",
            )
            tid2 = db.insert_track(
                youtube_id=None,
                file_path="Second.mp3",
                source="manual",
                status="active",
                position=1,
                title="Second Song",
            )
        assert [t["id"] for t in db.find_tracks("2")] == [tid1]
        assert [t["id"] for t in db.find_tracks(f"#{tid1}")] == [tid1]
        assert [t["id"] for t in db.find_tracks(f"id:{tid2}")] == [tid2]
        assert [t["id"] for t in db.find_tracks(f"ID:{tid1}")] == [tid1]
        assert [t["id"] for t in db.find_tracks("Second")] == [tid2]

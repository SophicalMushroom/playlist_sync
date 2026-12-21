"""SQLite persistence layer for playlist_sync."""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator, Optional

from playlist_sync.config import DB_FILENAME
from playlist_sync.gemini import DEFAULT_GEMINI_MODEL

SCHEMA_VERSION = "4"
DEFAULT_MUSICBRAINZ_ATTEMPTS = 1

DEFAULT_SETTINGS = {
    "schema_version": SCHEMA_VERSION,
    "cookies_browser": "firefox",
    "acoustid_api_key": "",
    "confidence_auto": "0.88",
    "confidence_review": "0.60",
    "duration_tolerance_sec": "60.0",
    "musicbrainz_attempts": str(DEFAULT_MUSICBRAINZ_ATTEMPTS),
    "gemini_api_key": "",
    "gemini_model": DEFAULT_GEMINI_MODEL,
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tracks (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    youtube_id            TEXT UNIQUE,
    file_path             TEXT UNIQUE,
    source                TEXT NOT NULL CHECK (source IN ('youtube', 'manual')),
    status                TEXT NOT NULL CHECK (status IN ('active', 'orphaned', 'removed')),
    position              INTEGER,
    anchor_youtube_id     TEXT,
    title                 TEXT,
    artist                TEXT,
    album                 TEXT,
    genres                TEXT NOT NULL DEFAULT '[]',
    release_year          INTEGER,
    duration_sec          REAL,
    raw_yt_title          TEXT,
    raw_yt_uploader       TEXT,
    raw_yt_thumbnail      TEXT,
    enrichment_status     TEXT NOT NULL DEFAULT 'pending'
                          CHECK (enrichment_status IN (
                              'pending', 'auto_tagged', 'pending_review', 'reviewed',
                              'fallback_only', 'fallback_retry'
                          )),
    enrichment_confidence REAL,
    enrichment_error      TEXT,
    enrichment_source     TEXT
                          CHECK (enrichment_source IS NULL OR enrichment_source IN (
                              'musicbrainz', 'acoustid', 'gemini', 'youtube', 'manual', 'existing_tags'
                          )),
    enrichment_provenance TEXT,
    tags_locked           INTEGER NOT NULL DEFAULT 0,
    added_date            TEXT NOT NULL,
    orphaned_at           TEXT,
    removed_at            TEXT,
    last_seen_at          TEXT
);

CREATE TABLE IF NOT EXISTS enrichment_candidates (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id               INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    provider               TEXT NOT NULL CHECK (provider IN ('musicbrainz', 'acoustid', 'youtube', 'gemini')),
    mb_recording_id        TEXT,
    mb_release_id          TEXT,
    candidate_title        TEXT,
    candidate_artist       TEXT,
    candidate_album        TEXT,
    candidate_genres       TEXT NOT NULL DEFAULT '[]',
    candidate_year         INTEGER,
    candidate_duration_sec REAL,
    cover_art_url          TEXT,
    score                  REAL NOT NULL,
    score_breakdown_json   TEXT,
    status                 TEXT NOT NULL DEFAULT 'pending'
                           CHECK (status IN ('pending', 'accepted', 'rejected')),
    created_at             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    added       INTEGER NOT NULL DEFAULT 0,
    orphaned    INTEGER NOT NULL DEFAULT 0,
    reactivated INTEGER NOT NULL DEFAULT 0,
    adopted     INTEGER NOT NULL DEFAULT 0,
    removed     INTEGER NOT NULL DEFAULT 0,
    errors      INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_tracks_status_pos ON tracks(status, position);
CREATE INDEX IF NOT EXISTS idx_tracks_yt_id ON tracks(youtube_id);
CREATE INDEX IF NOT EXISTS idx_candidates_track_status ON enrichment_candidates(track_id, status);
"""


class LibraryDB:
    """Manages SQLite state for a playlist_sync library."""

    def __init__(self, library_path: Path, conn: sqlite3.Connection) -> None:
        self.library_path = library_path
        self.db_path = library_path / DB_FILENAME
        self.conn = conn

    @classmethod
    def open(cls, library_path: Path) -> "LibraryDB":
        """Open an existing SQLite library database, migrating its schema if needed."""
        db_path = library_path / DB_FILENAME
        if not db_path.exists():
            raise FileNotFoundError(f"Database not found: {db_path}")
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute("PRAGMA foreign_keys=ON;")
        db = cls(library_path, conn)
        db._migrate_if_needed()
        return db

    @classmethod
    def init_new(
        cls,
        library_path: Path,
        playlist_url: str,
        cookies_browser: str = "firefox",
        overwrite: bool = False,
    ) -> "LibraryDB":
        """Create and initialize a new SQLite library database."""
        library_path.mkdir(parents=True, exist_ok=True)
        db_path = library_path / DB_FILENAME
        if db_path.exists():
            if not overwrite:
                raise FileExistsError(f"Database already exists: {db_path}")
            db_path.unlink()

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.executescript(SCHEMA_SQL)

        db = cls(library_path, conn)
        with db.transaction():
            for key, value in DEFAULT_SETTINGS.items():
                db.set_setting(key, value)
            db.set_setting("playlist_url", playlist_url)
            db.set_setting("cookies_browser", cookies_browser)
        return db

    def _migrate_if_needed(self) -> None:
        """Run any pending schema migrations, in order, starting from the stored version."""
        current = int(self.get_setting("schema_version", "1") or "1")
        if current < 2:
            self._migrate_v1_to_v2()
        if current < 3:
            self._migrate_v2_to_v3()
        if current < 4:
            self._migrate_v3_to_v4()

    def _migrate_v1_to_v2(self) -> None:
        """Rebuild enrichment_candidates to allow provider='gemini' and add raw_yt_thumbnail.

        Backs up the database file before the first migration, runs the DDL rebuild in a
        single transaction (rolling back entirely on any failure so the library stays at
        schema version 1), and is idempotent (skipped once schema_version >= 2).
        """
        backup_path = self.db_path.with_name(self.db_path.name + ".pre-v2.bak")
        if not backup_path.exists():
            self.conn.commit()
            shutil.copy2(self.db_path, backup_path)

        prev_isolation = self.conn.isolation_level
        self.conn.isolation_level = None  # Take manual control of the transaction for DDL.
        self.conn.execute("PRAGMA foreign_keys=OFF;")
        try:
            self.conn.execute("BEGIN;")
            self.conn.execute(
                """
                CREATE TABLE enrichment_candidates_new (
                    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                    track_id               INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
                    provider               TEXT NOT NULL CHECK (provider IN ('musicbrainz', 'acoustid', 'youtube', 'gemini')),
                    mb_recording_id        TEXT,
                    mb_release_id          TEXT,
                    candidate_title        TEXT,
                    candidate_artist       TEXT,
                    candidate_album        TEXT,
                    candidate_genres       TEXT NOT NULL DEFAULT '[]',
                    candidate_year         INTEGER,
                    candidate_duration_sec REAL,
                    cover_art_url          TEXT,
                    score                  REAL NOT NULL,
                    score_breakdown_json   TEXT,
                    status                 TEXT NOT NULL DEFAULT 'pending'
                                           CHECK (status IN ('pending', 'accepted', 'rejected')),
                    created_at             TEXT NOT NULL
                );
                """
            )
            self.conn.execute(
                """
                INSERT INTO enrichment_candidates_new (
                    id, track_id, provider, mb_recording_id, mb_release_id,
                    candidate_title, candidate_artist, candidate_album, candidate_genres,
                    candidate_year, candidate_duration_sec, cover_art_url, score,
                    score_breakdown_json, status, created_at
                )
                SELECT
                    id, track_id, provider, mb_recording_id, mb_release_id,
                    candidate_title, candidate_artist, candidate_album, candidate_genres,
                    candidate_year, candidate_duration_sec, cover_art_url, score,
                    score_breakdown_json, status, created_at
                FROM enrichment_candidates;
                """
            )
            self.conn.execute("DROP TABLE enrichment_candidates;")
            self.conn.execute(
                "ALTER TABLE enrichment_candidates_new RENAME TO enrichment_candidates;"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_candidates_track_status "
                "ON enrichment_candidates(track_id, status);"
            )
            self.conn.execute("ALTER TABLE tracks ADD COLUMN raw_yt_thumbnail TEXT;")

            fk_violations = self.conn.execute(
                "PRAGMA foreign_key_check(enrichment_candidates);"
            ).fetchall()
            if fk_violations:
                raise RuntimeError(
                    "Foreign key check failed while migrating enrichment_candidates to schema v2"
                )

            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES ('schema_version', '2') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value;"
            )
            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES ('gemini_api_key', '') "
                "ON CONFLICT(key) DO NOTHING;"
            )
            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES ('gemini_model', ?) "
                "ON CONFLICT(key) DO NOTHING;",
                (DEFAULT_GEMINI_MODEL,),
            )
            self.conn.execute("COMMIT;")
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise
        finally:
            self.conn.execute("PRAGMA foreign_keys=ON;")
            self.conn.isolation_level = prev_isolation

    def _migrate_v3_to_v4(self) -> None:
        """Add enrichment_source and enrichment_provenance columns to tracks."""
        backup_path = self.db_path.with_name(self.db_path.name + ".pre-v4.bak")
        if not backup_path.exists():
            self.conn.commit()
            shutil.copy2(self.db_path, backup_path)

        prev_isolation = self.conn.isolation_level
        self.conn.isolation_level = None
        try:
            self.conn.execute("BEGIN;")
            existing_cols = {
                r[1] for r in self.conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if "enrichment_source" not in existing_cols:
                self.conn.execute(
                    "ALTER TABLE tracks ADD COLUMN enrichment_source TEXT "
                    "CHECK (enrichment_source IS NULL OR enrichment_source IN ("
                    "'musicbrainz', 'acoustid', 'gemini', 'youtube', 'manual', 'existing_tags'"
                    "));"
                )
            if "enrichment_provenance" not in existing_cols:
                self.conn.execute(
                    "ALTER TABLE tracks ADD COLUMN enrichment_provenance TEXT;"
                )
            self.conn.execute(
                """
                UPDATE tracks
                SET enrichment_source = (
                    SELECT ec.provider
                    FROM enrichment_candidates ec
                    WHERE ec.track_id = tracks.id AND ec.status = 'accepted'
                    ORDER BY ec.id DESC
                    LIMIT 1
                )
                WHERE enrichment_source IS NULL
                  AND EXISTS (
                      SELECT 1 FROM enrichment_candidates ec
                      WHERE ec.track_id = tracks.id AND ec.status = 'accepted'
                  );
                """
            )
            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES ('schema_version', '4') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value;"
            )
            self.conn.execute("COMMIT;")
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise
        finally:
            self.conn.isolation_level = prev_isolation

    def _migrate_v2_to_v3(self) -> None:
        """Rebuild tracks to allow enrichment_status='fallback_retry' and add enrichment_error.

        Backs up the database file before migrating, runs the DDL rebuild in a single
        transaction (rolling back entirely on any failure so the library stays at schema
        version 2), and is idempotent (skipped once schema_version >= 3).
        """
        backup_path = self.db_path.with_name(self.db_path.name + ".pre-v3.bak")
        if not backup_path.exists():
            self.conn.commit()
            shutil.copy2(self.db_path, backup_path)

        prev_isolation = self.conn.isolation_level
        self.conn.isolation_level = None  # Take manual control of the transaction for DDL.
        self.conn.execute("PRAGMA foreign_keys=OFF;")
        try:
            self.conn.execute("BEGIN;")
            self.conn.execute(
                """
                CREATE TABLE tracks_new (
                    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                    youtube_id            TEXT UNIQUE,
                    file_path             TEXT UNIQUE,
                    source                TEXT NOT NULL CHECK (source IN ('youtube', 'manual')),
                    status                TEXT NOT NULL CHECK (status IN ('active', 'orphaned', 'removed')),
                    position              INTEGER,
                    anchor_youtube_id     TEXT,
                    title                 TEXT,
                    artist                TEXT,
                    album                 TEXT,
                    genres                TEXT NOT NULL DEFAULT '[]',
                    release_year          INTEGER,
                    duration_sec          REAL,
                    raw_yt_title          TEXT,
                    raw_yt_uploader       TEXT,
                    raw_yt_thumbnail      TEXT,
                    enrichment_status     TEXT NOT NULL DEFAULT 'pending'
                                          CHECK (enrichment_status IN (
                                              'pending', 'auto_tagged', 'pending_review', 'reviewed',
                                              'fallback_only', 'fallback_retry'
                                          )),
                    enrichment_confidence REAL,
                    enrichment_error      TEXT,
                    tags_locked           INTEGER NOT NULL DEFAULT 0,
                    added_date            TEXT NOT NULL,
                    orphaned_at           TEXT,
                    removed_at            TEXT,
                    last_seen_at          TEXT
                );
                """
            )
            self.conn.execute(
                """
                INSERT INTO tracks_new (
                    id, youtube_id, file_path, source, status, position, anchor_youtube_id,
                    title, artist, album, genres, release_year, duration_sec,
                    raw_yt_title, raw_yt_uploader, raw_yt_thumbnail,
                    enrichment_status, enrichment_confidence, tags_locked,
                    added_date, orphaned_at, removed_at, last_seen_at
                )
                SELECT
                    id, youtube_id, file_path, source, status, position, anchor_youtube_id,
                    title, artist, album, genres, release_year, duration_sec,
                    raw_yt_title, raw_yt_uploader, raw_yt_thumbnail,
                    enrichment_status, enrichment_confidence, tags_locked,
                    added_date, orphaned_at, removed_at, last_seen_at
                FROM tracks;
                """
            )
            self.conn.execute("DROP TABLE tracks;")
            self.conn.execute("ALTER TABLE tracks_new RENAME TO tracks;")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tracks_status_pos ON tracks(status, position);"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tracks_yt_id ON tracks(youtube_id);"
            )

            fk_violations = self.conn.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_violations:
                raise RuntimeError(
                    "Foreign key check failed while migrating tracks to schema v3"
                )

            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES ('schema_version', '3') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value;"
            )
            self.conn.execute("COMMIT;")
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise
        finally:
            self.conn.execute("PRAGMA foreign_keys=ON;")
            self.conn.isolation_level = prev_isolation

    def _migrate_v3_to_v4(self) -> None:
        """Add enrichment_source and enrichment_provenance columns to tracks."""
        backup_path = self.db_path.with_name(self.db_path.name + ".pre-v4.bak")
        if not backup_path.exists():
            self.conn.commit()
            shutil.copy2(self.db_path, backup_path)

        prev_isolation = self.conn.isolation_level
        self.conn.isolation_level = None
        try:
            self.conn.execute("BEGIN;")
            existing_cols = {
                r[1] for r in self.conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if "enrichment_source" not in existing_cols:
                self.conn.execute(
                    "ALTER TABLE tracks ADD COLUMN enrichment_source TEXT "
                    "CHECK (enrichment_source IS NULL OR enrichment_source IN ("
                    "'musicbrainz', 'acoustid', 'gemini', 'youtube', 'manual', 'existing_tags'"
                    "));"
                )
            if "enrichment_provenance" not in existing_cols:
                self.conn.execute(
                    "ALTER TABLE tracks ADD COLUMN enrichment_provenance TEXT;"
                )
            self.conn.execute(
                """
                UPDATE tracks
                SET enrichment_source = (
                    SELECT ec.provider
                    FROM enrichment_candidates ec
                    WHERE ec.track_id = tracks.id AND ec.status = 'accepted'
                    ORDER BY ec.id DESC
                    LIMIT 1
                )
                WHERE enrichment_source IS NULL
                  AND EXISTS (
                      SELECT 1 FROM enrichment_candidates ec
                      WHERE ec.track_id = tracks.id AND ec.status = 'accepted'
                  );
                """
            )
            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES ('schema_version', '4') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value;"
            )
            self.conn.execute("COMMIT;")
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise
        finally:
            self.conn.isolation_level = prev_isolation

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "LibraryDB":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        try:
            yield
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # --- Settings ---

    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row is not None else default

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )

    def get_float_setting(self, key: str, default: float) -> float:
        raw = self.get_setting(key)
        if raw is None or raw == "":
            return default
        return float(raw)

    def get_all_settings(self) -> dict[str, str]:
        rows = self.conn.execute("SELECT key, value FROM settings ORDER BY key").fetchall()
        return {r["key"]: r["value"] for r in rows}

    # --- Track queries ---

    @staticmethod
    def _track_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        track = dict(row)
        track["genres"] = json.loads(track["genres"])
        raw_prov = track.get("enrichment_provenance")
        if isinstance(raw_prov, str) and raw_prov:
            try:
                parsed_prov = json.loads(raw_prov)
                track["enrichment_provenance"] = (
                    parsed_prov if isinstance(parsed_prov, dict) else None
                )
            except (TypeError, ValueError):
                track["enrichment_provenance"] = None
        else:
            track["enrichment_provenance"] = None
        return track

    @classmethod
    def _row_to_dict(cls, row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
        return cls._track_row_to_dict(row) if row is not None else None

    def get_track(self, track_id: int) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM tracks WHERE id = ?", (track_id,)
        ).fetchone()
        return self._row_to_dict(row)

    def get_by_youtube_id(self, youtube_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM tracks WHERE youtube_id = ?", (youtube_id,)
        ).fetchone()
        return self._row_to_dict(row)

    def get_by_file_path(self, rel_path: str) -> Optional[dict[str, Any]]:
        norm = rel_path.replace("\\", "/")
        row = self.conn.execute(
            "SELECT * FROM tracks WHERE lower(file_path) = lower(?)", (norm,)
        ).fetchone()
        return self._row_to_dict(row)

    def get_by_position(self, position: int) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM tracks WHERE status IN ('active', 'orphaned') AND position = ?",
            (position,),
        ).fetchone()
        return self._row_to_dict(row)

    def list_tracks(
        self,
        statuses: tuple[str, ...] = ("active", "orphaned"),
        source: Optional[str] = None,
        search: Optional[str] = None,
        enrichment_status: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        if source:
            clauses.append("source = ?")
            params.append(source)
        if enrichment_status:
            clauses.append("enrichment_status = ?")
            params.append(enrichment_status)
        if search:
            like = f"%{search.lower()}%"
            clauses.append(
                "(lower(coalesce(title, '')) LIKE ? "
                "OR lower(coalesce(artist, '')) LIKE ? "
                "OR lower(coalesce(album, '')) LIKE ? "
                "OR lower(coalesce(file_path, '')) LIKE ? "
                "OR lower(coalesce(youtube_id, '')) LIKE ?)"
            )
            params.extend([like, like, like, like, like])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM tracks
            {where}
            ORDER BY
                CASE WHEN position IS NULL THEN 1 ELSE 0 END,
                position ASC,
                id ASC
        """
        rows = self.conn.execute(sql, params).fetchall()
        return [self._track_row_to_dict(r) for r in rows]

    def all_file_paths_lower(self) -> set[str]:
        rows = self.conn.execute(
            "SELECT file_path FROM tracks WHERE file_path IS NOT NULL"
        ).fetchall()
        return {r["file_path"].lower() for r in rows}

    def find_tracks(
        self, query: str, include_removed: bool = False
    ) -> list[dict[str, Any]]:
        """Resolve a song by 1-based position, #id / id:<num>, youtube_id, or title/path substring."""
        q = query.strip()
        statuses = ("active", "orphaned", "removed") if include_removed else ("active", "orphaned")

        if q.startswith("#") and q[1:].isdigit():
            t = self.get_track(int(q[1:]))
            if t and (include_removed or t["status"] != "removed"):
                return [t]
            return []

        if q.lower().startswith("id:") and q[3:].isdigit():
            t = self.get_track(int(q[3:]))
            if t and (include_removed or t["status"] != "removed"):
                return [t]
            return []

        if q.isdigit():
            pos = int(q)
            t = self.get_by_position(pos)
            return [t] if t else []

        yt_match = self.get_by_youtube_id(q)
        if yt_match and (include_removed or yt_match["status"] != "removed"):
            return [yt_match]

        return self.list_tracks(statuses=statuses, search=q)

    # --- Track mutations ---

    def insert_track(
        self,
        *,
        youtube_id: Optional[str],
        file_path: Optional[str],
        source: str,
        status: str = "active",
        position: Optional[int] = None,
        anchor_youtube_id: Optional[str] = None,
        title: Optional[str] = None,
        artist: Optional[str] = None,
        album: Optional[str] = None,
        genres: Optional[list[str]] = None,
        release_year: Optional[int] = None,
        duration_sec: Optional[float] = None,
        raw_yt_title: Optional[str] = None,
        raw_yt_uploader: Optional[str] = None,
        raw_yt_thumbnail: Optional[str] = None,
        enrichment_status: str = "pending",
        enrichment_confidence: Optional[float] = None,
        enrichment_error: Optional[str] = None,
        enrichment_source: Optional[str] = None,
        enrichment_provenance: Optional[dict[str, Any]] = None,
        tags_locked: int = 0,
        added_date: Optional[str] = None,
        last_seen_at: Optional[str] = None,
    ) -> int:
        norm_path = file_path.replace("\\", "/") if file_path else None
        today = date.today().isoformat()
        prov_json = (
            json.dumps(enrichment_provenance) if enrichment_provenance is not None else None
        )
        cur = self.conn.execute(
            """
            INSERT INTO tracks (
                youtube_id, file_path, source, status, position, anchor_youtube_id,
                title, artist, album, genres, release_year, duration_sec,
                raw_yt_title, raw_yt_uploader, raw_yt_thumbnail, enrichment_status,
                enrichment_confidence, enrichment_error, enrichment_source,
                enrichment_provenance, tags_locked, added_date, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                youtube_id,
                norm_path,
                source,
                status,
                position,
                anchor_youtube_id,
                title,
                artist,
                album,
                json.dumps(genres or []),
                release_year,
                duration_sec,
                raw_yt_title,
                raw_yt_uploader,
                raw_yt_thumbnail,
                enrichment_status,
                enrichment_confidence,
                enrichment_error,
                enrichment_source,
                prov_json,
                tags_locked,
                added_date or today,
                last_seen_at,
            ),
        )
        return int(cur.lastrowid)

    def update_track(self, track_id: int, **fields: Any) -> None:
        if not fields:
            return
        if "genres" in fields:
            fields["genres"] = json.dumps(fields["genres"])
        if "enrichment_provenance" in fields:
            prov = fields["enrichment_provenance"]
            fields["enrichment_provenance"] = (
                json.dumps(prov) if prov is not None else None
            )
        if "file_path" in fields and fields["file_path"] is not None:
            fields["file_path"] = str(fields["file_path"]).replace("\\", "/")
        assignments = ", ".join(f"{col} = ?" for col in fields)
        values = list(fields.values()) + [track_id]
        self.conn.execute(f"UPDATE tracks SET {assignments} WHERE id = ?", values)

    def set_positions(self, ordered_track_ids: list[int]) -> None:
        """Assign 1-based positions to active/orphaned tracks and NULL to others."""
        self.conn.execute("UPDATE tracks SET position = NULL WHERE status = 'removed'")
        for idx, track_id in enumerate(ordered_track_ids, start=1):
            self.conn.execute(
                "UPDATE tracks SET position = ? WHERE id = ?", (idx, track_id)
            )

    def next_position(self) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(position), 0) AS max_pos FROM tracks "
            "WHERE status IN ('active', 'orphaned')"
        ).fetchone()
        return int(row["max_pos"]) + 1

    # --- Enrichment candidates ---

    def replace_pending_candidates(
        self, track_id: int, candidates: list[dict[str, Any]]
    ) -> None:
        self.conn.execute(
            "DELETE FROM enrichment_candidates WHERE track_id = ? AND status = 'pending'",
            (track_id,),
        )
        now = datetime.now().isoformat(timespec="seconds")
        for cand in candidates:
            self.conn.execute(
                """
                INSERT INTO enrichment_candidates (
                    track_id, provider, mb_recording_id, mb_release_id,
                    candidate_title, candidate_artist, candidate_album, candidate_genres,
                    candidate_year, candidate_duration_sec, cover_art_url,
                    score, score_breakdown_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    track_id,
                    cand["provider"],
                    cand.get("mb_recording_id"),
                    cand.get("mb_release_id"),
                    cand.get("candidate_title"),
                    cand.get("candidate_artist"),
                    cand.get("candidate_album"),
                    json.dumps(cand.get("candidate_genres") or []),
                    cand.get("candidate_year"),
                    cand.get("candidate_duration_sec"),
                    cand.get("cover_art_url"),
                    cand["score"],
                    json.dumps(cand.get("score_breakdown", {})),
                    cand.get("status", "pending"),
                    now,
                ),
            )

    @staticmethod
    def _candidate_row_to_dict(candidate: sqlite3.Row) -> dict[str, Any]:
        candidate_dict = dict(candidate)
        candidate_dict["candidate_genres"] = json.loads(
            candidate_dict["candidate_genres"]
        )
        raw_breakdown = candidate_dict.get("score_breakdown_json")
        try:
            parsed_breakdown = json.loads(raw_breakdown) if raw_breakdown else {}
        except (TypeError, ValueError):
            parsed_breakdown = {}
        candidate_dict["score_breakdown"] = (
            parsed_breakdown if isinstance(parsed_breakdown, dict) else {}
        )
        return candidate_dict

    def get_latest_accepted_candidate(self, track_id: int) -> Optional[dict[str, Any]]:
        """Return the most recently accepted enrichment candidate for *track_id*, if any."""
        row = self.conn.execute(
            "SELECT * FROM enrichment_candidates "
            "WHERE track_id = ? AND status = 'accepted' "
            "ORDER BY id DESC LIMIT 1",
            (track_id,),
        ).fetchone()
        return self._candidate_row_to_dict(row) if row is not None else None

    def get_pending_reviews(self) -> list[dict[str, Any]]:
        """Return tracks in pending_review along with their pending candidate list."""
        tracks = self.list_tracks(
            statuses=("active", "orphaned"), enrichment_status="pending_review"
        )
        results: list[dict[str, Any]] = []
        for track in tracks:
            cands = self.conn.execute(
                "SELECT * FROM enrichment_candidates "
                "WHERE track_id = ? AND status = 'pending' "
                "ORDER BY score DESC, id ASC",
                (track["id"],),
            ).fetchall()
            track["candidates"] = [self._candidate_row_to_dict(c) for c in cands]
            results.append(track)
        return results

    def resolve_candidate(self, candidate_id: int, status: str) -> None:
        self.conn.execute(
            "UPDATE enrichment_candidates SET status = ? WHERE id = ?",
            (status, candidate_id),
        )

    def reject_all_pending_candidates(self, track_id: int) -> None:
        self.conn.execute(
            "UPDATE enrichment_candidates SET status = 'rejected' "
            "WHERE track_id = ? AND status = 'pending'",
            (track_id,),
        )

    # --- Sync history & stats ---

    def record_sync_run(
        self,
        started_at: str,
        finished_at: str,
        *,
        added: int = 0,
        orphaned: int = 0,
        reactivated: int = 0,
        adopted: int = 0,
        removed: int = 0,
        errors: int = 0,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO sync_runs (
                started_at, finished_at, added, orphaned, reactivated, adopted, removed, errors
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (started_at, finished_at, added, orphaned, reactivated, adopted, removed, errors),
        )

    def count_stats(self) -> dict[str, int]:
        row = self.conn.execute(
            """
            SELECT
                SUM(CASE WHEN status IN ('active', 'orphaned') THEN 1 ELSE 0 END) AS total,
                SUM(CASE WHEN status = 'active' AND source = 'youtube' THEN 1 ELSE 0 END) AS youtube_active,
                SUM(CASE WHEN status = 'active' AND source = 'manual' THEN 1 ELSE 0 END) AS manual_active,
                SUM(CASE WHEN status = 'orphaned' THEN 1 ELSE 0 END) AS orphaned,
                SUM(CASE WHEN status = 'removed' THEN 1 ELSE 0 END) AS removed,
                SUM(CASE WHEN status IN ('active', 'orphaned') AND enrichment_status = 'pending_review' THEN 1 ELSE 0 END) AS pending_review,
                SUM(CASE WHEN status IN ('active', 'orphaned') AND enrichment_status = 'pending' THEN 1 ELSE 0 END) AS pending_enrich,
                SUM(CASE WHEN status IN ('active', 'orphaned') AND enrichment_status = 'fallback_retry' THEN 1 ELSE 0 END) AS fallback_retry
            FROM tracks
            """
        ).fetchone()
        return {k: int(row[k] or 0) for k in row.keys()}

"""Tests for tiered metadata enrichment, scoring, thresholds, cover art, and tag locking."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable
from unittest.mock import MagicMock

import pytest
import requests

from playlist_sync.db import LibraryDB
from playlist_sync.enrich import enrich_track, score_candidate, search_musicbrainz
from playlist_sync.tagging import crop_thumbnail_square, read_mp3_info, write_mp3_tags
from playlist_sync.youtube import _normalize_yt_info
from conftest import make_jpeg_bytes


def _mock_session(mb_recordings: list[dict[str, Any]], art_bytes: bytes | None = None) -> MagicMock:
    sess = MagicMock()

    def _get(url: str, **_kwargs: Any) -> MagicMock:
        resp = MagicMock()
        if "musicbrainz.org" in url:
            resp.status_code = 200
            resp.json.return_value = {"recordings": mb_recordings}
        elif art_bytes is not None:
            resp.status_code = 200
            resp.content = art_bytes
        else:
            resp.status_code = 404
            resp.content = b""
        return resp

    sess.get.side_effect = _get
    return sess


def test_score_candidate_duration_veto_and_version_penalty() -> None:
    veto_score, breakdown = score_candidate("Song", ["Artist"], 200.0, "Song", "Artist", 270.0)
    assert veto_score == 0.0
    assert breakdown["reason"] == "duration_veto"

    # The score falls steadily as the duration gap grows
    exact, _ = score_candidate("Song", ["Artist"], 200.0, "Song", "Artist", 200.0)
    near, _ = score_candidate("Song", ["Artist"], 200.0, "Song", "Artist", 205.0)
    far, _ = score_candidate("Song", ["Artist"], 200.0, "Song", "Artist", 250.0)
    assert exact > near >= 0.88
    assert 0.60 <= far < 0.88

    remix_score, _ = score_candidate(
        "Rapture (Avicii Remix)", ["Nadia Ali"], 200.0, "Rapture", "Nadia Ali", 200.0
    )
    assert remix_score < 0.75


def test_youtube_metadata_normalizes_multiple_genres() -> None:
    metadata = _normalize_yt_info(
        {"title": "Track", "genres": ["Pop", "Rock", "pop"]}, "video-id"
    )

    assert metadata["genres"] == ["Pop", "Rock"]


def test_musicbrainz_retries_503_before_returning_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    limiter = MagicMock()
    sleep = MagicMock()
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", limiter)
    monkeypatch.setattr("playlist_sync.enrich.time.sleep", sleep)
    unavailable = MagicMock(status_code=503)
    success = MagicMock(status_code=200)
    success.json.return_value = {"recordings": [{"title": "Song"}]}
    session = MagicMock()
    session.get.side_effect = [unavailable, unavailable, success]

    candidates = search_musicbrainz("Song", [], None, session=session)

    assert candidates[0]["candidate_title"] == "Song"
    assert session.get.call_count == limiter.call_count == 3
    assert [call.args[0] for call in sleep.call_args_list] == [2, 4]


def test_musicbrainz_persistent_503_leaves_track_pending(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_mp3(lib_dir / "Song.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id=None, file_path="Song.mp3", source="manual",
            status="active", position=1,
        )
    track = db.get_track(tid)
    assert track is not None
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    monkeypatch.setattr("playlist_sync.enrich.time.sleep", lambda _: None)
    session = MagicMock()
    session.get.return_value.status_code = 503

    with pytest.raises(requests.HTTPError, match="MusicBrainz.*503"):
        enrich_track(db, track, session=session)

    assert session.get.call_count == 4
    assert db.get_track(tid)["enrichment_status"] == "pending"


def test_musicbrainz_does_not_retry_other_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    session = MagicMock()
    session.get.return_value.status_code = 404

    assert search_musicbrainz("Song", [], None, session=session) == []
    assert session.get.call_count == 1


def test_enrich_auto_tags_high_confidence_match(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    mp3_path = make_mp3(lib_dir / "Yanni - Aria (Official Video).mp3", frames=120)
    dur = read_mp3_info(mp3_path)["duration_sec"]
    with db.transaction():
        tid = db.insert_track(
            youtube_id="yt1",
            file_path="Yanni - Aria (Official Video).mp3",
            source="youtube",
            status="active",
            position=1,
            duration_sec=dur,
        )
    track = db.get_track(tid)
    assert track is not None

    art = make_jpeg_bytes(400, 400)
    sess = _mock_session(
        [
            {
                "id": "rec-1",
                "title": "Aria",
                "length": int(round(dur * 1000)),
                "artist-credit": [{"artist": {"name": "Yanni"}}],
                "tags": [{"name": "Rock"}, {"name": "pop"}],
                "releases": [
                    {
                        "id": "rel-1",
                        "title": "Dare to Dream",
                        "status": "Official",
                        "date": "1992-03-17",
                        "release-group": {"primary-type": "Album"},
                    }
                ],
            }
        ],
        art_bytes=art,
    )

    status = enrich_track(
        db,
        track,
        yt_meta={
            "title": "Yanni - Aria (Official Video)",
            "duration": dur,
            "genres": ["Pop", "Electronic"],
        },
        session=sess,
    )
    assert status == "auto_tagged"
    updated = db.get_track(tid)
    assert updated["title"] == "Aria"
    assert updated["artist"] == "Yanni"
    assert updated["album"] == "Dare to Dream"
    assert updated["release_year"] == 1992
    assert updated["genres"] == ["Pop", "Electronic", "Rock"]

    tags = read_mp3_info(mp3_path)
    assert tags["title"] == "Aria"
    assert tags["artist"] == "Yanni"
    assert tags["album"] == "Dare to Dream"
    assert tags["genres"] == ["Pop", "Electronic", "Rock"]
    assert tags["has_art"] is True
    # Filename stays completely untouched
    assert mp3_path.exists()


def test_write_mp3_tags_round_trips_multiple_genres(
    lib_dir: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    mp3_path = make_mp3(lib_dir / "Genres.mp3", frames=120)

    write_mp3_tags(mp3_path, genres=["Rock", "Pop", "rock"])

    assert read_mp3_info(mp3_path)["genres"] == ["Rock", "Pop"]


def test_enrich_queues_medium_confidence_for_review_and_applies_square_yt_thumb(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    mp3_path = make_mp3(lib_dir / "Artist - Track Name.mp3", frames=120)
    dur = read_mp3_info(mp3_path)["duration_sec"]
    with db.transaction():
        tid = db.insert_track(
            youtube_id="yt2",
            file_path="Artist - Track Name.mp3",
            source="youtube",
            status="active",
            position=1,
            duration_sec=dur,
        )
    track = db.get_track(tid)
    assert track is not None

    wide_thumb = make_jpeg_bytes(640, 360)
    sess = _mock_session(
        [
            {
                "id": "rec-2",
                "title": "Track Name (Acoustic)",
                "length": int(round(dur * 1000)),
                "artist-credit": [{"artist": {"name": "Artist"}}],
                "releases": [],
            }
        ],
        art_bytes=wide_thumb,
    )

    status = enrich_track(
        db,
        track,
        yt_meta={
            "title": "Artist - Track Name",
            "duration": dur,
            "thumbnail": "https://img.youtube.com/vi/yt2/maxresdefault.jpg",
        },
        session=sess,
    )
    assert status == "pending_review"
    reviews = db.get_pending_reviews()
    assert len(reviews) == 1
    assert reviews[0]["candidates"][0]["candidate_title"] == "Track Name (Acoustic)"

    tags = read_mp3_info(mp3_path)
    assert tags["title"] == "Track Name"
    assert tags["artist"] == "Artist"
    assert tags["album"] is None  # blank fallback, no fake placeholder
    assert tags["has_art"] is True


def test_enrich_skips_locked_tracks(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    mp3_path = make_mp3(lib_dir / "Custom.mp3", frames=120)
    write_mp3_tags(mp3_path, title="My Title", artist="My Artist")
    with db.transaction():
        tid = db.insert_track(
            youtube_id=None,
            file_path="Custom.mp3",
            source="manual",
            status="active",
            position=1,
            title="My Title",
            artist="My Artist",
            tags_locked=1,
        )
    track = db.get_track(tid)
    assert enrich_track(db, track) == "skipped_locked"
    assert read_mp3_info(mp3_path)["title"] == "My Title"


def test_crop_thumbnail_square() -> None:
    from io import BytesIO
    from PIL import Image

    wide = make_jpeg_bytes(640, 360)
    sq_bytes = crop_thumbnail_square(wide)
    assert sq_bytes is not None
    with Image.open(BytesIO(sq_bytes)) as img:
        assert img.size == (360, 360)

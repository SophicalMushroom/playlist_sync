"""Tests for tiered metadata enrichment, scoring, thresholds, cover art, and tag locking."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable
from unittest.mock import MagicMock

import pytest
import requests

from playlist_sync.db import LibraryDB
from playlist_sync.enrich import enrich_track, enrich_tracks_batch, score_candidate, search_musicbrainz
from playlist_sync.gemini import GeminiBatchOutcome, GeminiError, GeminiMatchResult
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

    candidates = search_musicbrainz("Song", [], None, max_attempts=3, session=session)

    assert candidates[0]["candidate_title"] == "Song"
    assert session.get.call_count == limiter.call_count == 3
    assert [call.args[0] for call in sleep.call_args_list] == [2, 4]


@pytest.mark.parametrize("legacy_library", [False, True])
def test_musicbrainz_persistent_503_leaves_track_pending(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch, legacy_library: bool,
) -> None:
    make_mp3(lib_dir / "Song.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id=None, file_path="Song.mp3", source="manual",
            status="active", position=1,
        )
        if legacy_library:
            db.conn.execute("DELETE FROM settings WHERE key = 'musicbrainz_attempts'")
    track = db.get_track(tid)
    assert track is not None
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    monkeypatch.setattr("playlist_sync.enrich.time.sleep", lambda _: None)
    session = MagicMock()
    session.get.return_value.status_code = 503

    status = enrich_track(db, track, session=session)

    assert session.get.call_count == 1
    assert status == "fallback_retry"
    updated = db.get_track(tid)
    assert updated["enrichment_status"] == "fallback_retry"
    assert "503" in (updated["enrichment_error"] or "")


def test_musicbrainz_does_not_retry_other_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    session = MagicMock()
    session.get.return_value.status_code = 404

    assert search_musicbrainz("Song", [], None, session=session) == []
    assert session.get.call_count == 1


def test_musicbrainz_rejects_invalid_attempts() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        search_musicbrainz("Song", [], None, max_attempts=0)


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


def _no_mb_session() -> MagicMock:
    """A session returning no MusicBrainz candidates, forcing the below-threshold path."""
    return _mock_session([])


def test_enrich_track_gemini_match_goes_to_review_ordered_first(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    mp3_path = make_mp3(lib_dir / "noisy filename.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id="ytg1", file_path="noisy filename.mp3", source="youtube",
            status="active", position=1,
        )
        db.set_setting("gemini_api_key", "fake-key")
    track = db.get_track(tid)
    assert track is not None

    captured: dict[str, Any] = {}

    def _fake_query(items: Any, *, api_key: str, model: str, session: Any = None, max_retries: int = 5) -> dict[str, GeminiMatchResult]:
        captured["api_key"] = api_key
        captured["item_ids"] = [i.item_id for i in items]
        return {
            items[0].item_id: GeminiMatchResult(
                item_id=items[0].item_id,
                match_status="match",
                title="Real Song",
                artists=["Real Artist"],
                album="Real Album",
                genres=["Pop"],
                confidence=0.4,  # below MB review threshold, but Gemini always goes to review
            )
        }

    monkeypatch.setattr("playlist_sync.enrich.query_gemini_batch", _fake_query)

    status = enrich_track(db, track, session=_no_mb_session())

    assert status == "pending_review"
    assert captured["api_key"] == "fake-key"
    reviews = db.get_pending_reviews()
    assert len(reviews) == 1
    cands = reviews[0]["candidates"]
    assert cands[0]["provider"] == "gemini"
    assert cands[0]["candidate_title"] == "Real Song"
    assert cands[0]["candidate_artist"] == "Real Artist"
    assert reviews[0]["enrichment_confidence"] == 0.4

    # Fallback tags (not the unverified Gemini title) stay on the MP3 until accepted in review
    tags = read_mp3_info(mp3_path)
    assert tags["title"] != "Real Song"


def test_enrich_track_gemini_not_found_falls_back_to_catalog_candidate(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    mp3_path = make_mp3(lib_dir / "Artist - Track Name.mp3", frames=120)
    dur = read_mp3_info(mp3_path)["duration_sec"]
    with db.transaction():
        tid = db.insert_track(
            youtube_id="ytg2", file_path="Artist - Track Name.mp3", source="youtube",
            status="active", position=1, duration_sec=dur,
        )
        db.set_setting("gemini_api_key", "fake-key")
    track = db.get_track(tid)
    assert track is not None

    sess = _mock_session(
        [
            {
                "id": "rec-2",
                "title": "Track Name (Acoustic)",
                "length": int(round(dur * 1000)),
                "artist-credit": [{"artist": {"name": "Artist"}}],
                "releases": [],
            }
        ]
    )

    def _fake_query(items: Any, **_kwargs: Any) -> dict[str, GeminiMatchResult]:
        return {items[0].item_id: GeminiMatchResult(item_id=items[0].item_id, match_status="not_found")}

    monkeypatch.setattr("playlist_sync.enrich.query_gemini_batch", _fake_query)

    status = enrich_track(db, track, session=sess)

    assert status == "pending_review"
    reviews = db.get_pending_reviews()
    assert reviews[0]["candidates"][0]["provider"] == "musicbrainz"


def test_enrich_track_gemini_provider_error_leaves_track_pending(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    make_mp3(lib_dir / "Song.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id="ytg3", file_path="Song.mp3", source="youtube", status="active", position=1,
        )
        db.set_setting("gemini_api_key", "fake-key")
    track = db.get_track(tid)
    assert track is not None

    def _raise(*_args: Any, **_kwargs: Any) -> dict[str, GeminiMatchResult]:
        raise GeminiError("quota exceeded")

    monkeypatch.setattr("playlist_sync.enrich.query_gemini_batch", _raise)

    status = enrich_track(db, track, session=_no_mb_session())

    assert status == "fallback_retry"
    updated = db.get_track(tid)
    assert updated["enrichment_status"] == "fallback_retry"
    assert "quota exceeded" in (updated["enrichment_error"] or "")


def test_enrich_track_disabled_gemini_ignores_key(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    make_mp3(lib_dir / "Song.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id="ytg4", file_path="Song.mp3", source="youtube", status="active", position=1,
        )
        db.set_setting("gemini_api_key", "fake-key")
    track = db.get_track(tid)
    assert track is not None

    def _should_not_be_called(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Gemini should not be called when use_gemini=False")

    monkeypatch.setattr("playlist_sync.enrich.query_gemini_batch", _should_not_be_called)

    status = enrich_track(db, track, session=_no_mb_session(), use_gemini=False)
    assert status == "fallback_only"


def test_resolve_cover_art_never_replaces_existing_embedded_art(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    mp3_path = make_mp3(lib_dir / "Yanni - Aria.mp3", frames=120)
    dur = read_mp3_info(mp3_path)["duration_sec"]
    write_mp3_tags(mp3_path, cover_bytes=make_jpeg_bytes(400, 400))
    assert read_mp3_info(mp3_path)["has_art"] is True

    with db.transaction():
        tid = db.insert_track(
            youtube_id="ytart", file_path="Yanni - Aria.mp3", source="youtube",
            status="active", position=1, duration_sec=dur,
        )
    track = db.get_track(tid)
    assert track is not None

    sess = _mock_session(
        [
            {
                "id": "rec-1",
                "title": "Aria",
                "length": int(round(dur * 1000)),
                "artist-credit": [{"artist": {"name": "Yanni"}}],
                "releases": [],
            }
        ],
        art_bytes=make_jpeg_bytes(100, 100),
    )

    status = enrich_track(
        db, track, yt_meta={"title": "Yanni - Aria", "duration": dur, "thumbnail": "https://img/thumb.jpg"},
        session=sess,
    )
    assert status == "auto_tagged"
    # The track's own embedded art is kept; it is not replaced by the catalog cover or the thumbnail.
    assert read_mp3_info(mp3_path)["has_art"] is True


def test_enrich_tracks_batch_sends_one_gemini_request_for_multiple_tracks(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    track_ids = []
    for i in range(2):
        make_mp3(lib_dir / f"Song{i}.mp3", frames=120)
        with db.transaction():
            tid = db.insert_track(
                youtube_id=f"ytb{i}", file_path=f"Song{i}.mp3", source="youtube",
                status="active", position=i + 1,
            )
            track_ids.append(tid)
    with db.transaction():
        db.set_setting("gemini_api_key", "fake-key")

    calls: list[int] = []

    def _fake_resolve_batches(items: Any, **_kwargs: Any) -> GeminiBatchOutcome:
        calls.append(len(items))
        return GeminiBatchOutcome(
            results={
                item.item_id: GeminiMatchResult(item_id=item.item_id, match_status="not_found")
                for item in items
            }
        )

    monkeypatch.setattr("playlist_sync.enrich.resolve_batches", _fake_resolve_batches)

    tracks = [db.get_track(tid) for tid in track_ids]
    statuses = enrich_tracks_batch(db, tracks, session=_no_mb_session())

    assert calls == [2]  # both tracks resolved in a single batched call
    assert all(s == "fallback_only" for s in statuses.values())


def test_enrich_tracks_batch_isolates_prep_errors_from_other_tracks(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_mp3(lib_dir / "Bad.mp3", frames=120)
    make_mp3(lib_dir / "Good.mp3", frames=120)
    with db.transaction():
        bad_id = db.insert_track(
            youtube_id=None, file_path="Bad.mp3", source="manual", status="active", position=1,
        )
        good_id = db.insert_track(
            youtube_id=None, file_path="Good.mp3", source="manual", status="active", position=2,
        )

    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    monkeypatch.setattr("playlist_sync.enrich.time.sleep", lambda _s: None)

    unavailable = MagicMock(status_code=503)
    empty_ok = MagicMock(status_code=200)
    empty_ok.json.return_value = {"recordings": []}
    session = MagicMock()
    session.get.side_effect = [unavailable, empty_ok]

    tracks = [db.get_track(bad_id), db.get_track(good_id)]
    statuses = enrich_tracks_batch(db, tracks, session=session)

    assert statuses[bad_id] == "fallback_retry"
    assert db.get_track(bad_id)["enrichment_status"] == "fallback_retry"
    assert "503" in (db.get_track(bad_id)["enrichment_error"] or "")
    assert statuses[good_id] == "fallback_only"
    assert db.get_track(good_id)["enrichment_status"] == "fallback_only"
    assert db.get_track(good_id)["enrichment_error"] is None


def test_enrich_tracks_batch_opens_musicbrainz_circuit_breaker(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    track_ids = []
    for i in range(5):
        make_mp3(lib_dir / f"Down{i}.mp3", frames=120)
        with db.transaction():
            tid = db.insert_track(
                youtube_id=None, file_path=f"Down{i}.mp3", source="manual",
                status="active", position=i + 1,
            )
            track_ids.append(tid)

    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    monkeypatch.setattr("playlist_sync.enrich.time.sleep", lambda _s: None)
    session = MagicMock()
    session.get.return_value = MagicMock(status_code=503)

    tracks = [db.get_track(tid) for tid in track_ids]
    statuses = enrich_tracks_batch(db, tracks, session=session, use_gemini=False)

    # Breaker trips after 3 consecutive failures, so tracks 4 and 5 never hit MusicBrainz
    assert session.get.call_count == 3
    assert all(statuses[tid] == "fallback_retry" for tid in track_ids)
    assert "circuit breaker" in (db.get_track(track_ids[-1])["enrichment_error"] or "").lower()


def test_enrich_tracks_batch_chunks_and_opens_gemini_circuit_breaker(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    track_ids = []
    for i in range(4):
        make_mp3(lib_dir / f"GemChunk{i}.mp3", frames=120)
        with db.transaction():
            tid = db.insert_track(
                youtube_id=f"ytc{i}", file_path=f"GemChunk{i}.mp3", source="youtube",
                status="active", position=i + 1,
            )
            track_ids.append(tid)
    with db.transaction():
        db.set_setting("gemini_api_key", "fake-key")

    gemini_calls: list[list[str]] = []

    def _failing_resolve(items: Any, **_kwargs: Any) -> GeminiBatchOutcome:
        ids = [i.item_id for i in items]
        gemini_calls.append(ids)
        return GeminiBatchOutcome(
            errors=["HTTP 429 quota exceeded"],
            failed_item_ids=set(ids),
            circuit_open=True,
        )

    monkeypatch.setattr("playlist_sync.enrich.resolve_batches", _failing_resolve)

    seen_events: list[tuple[int, str]] = []
    tracks = [db.get_track(tid) for tid in track_ids]
    statuses = enrich_tracks_batch(
        db,
        tracks,
        session=_no_mb_session(),
        gemini_chunk_size=2,
        progress_cb=lambda t, s: seen_events.append((t["id"], s)),
    )

    # Chunk 1 fails and trips the breaker; chunk 2 skips Gemini completely
    assert len(gemini_calls) == 1
    assert len(seen_events) == 4
    assert all(statuses[tid] == "fallback_retry" for tid in track_ids)
    assert "circuit breaker" in (db.get_track(track_ids[-1])["enrichment_error"] or "").lower()


def test_fallback_write_preserves_existing_id3_tags(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    mp3_path = make_mp3(lib_dir / "NoSeparator.mp3", frames=120)
    write_mp3_tags(
        mp3_path,
        artist="Existing Artist",
        album="Existing Album",
        genres=["Indie"],
        release_year=2018,
    )
    with db.transaction():
        tid = db.insert_track(
            youtube_id=None, file_path="NoSeparator.mp3", source="manual",
            status="active", position=1,
        )

    status = enrich_track(db, db.get_track(tid), offline=True)
    assert status == "fallback_retry"

    info = read_mp3_info(mp3_path)
    assert info["title"] == "NoSeparator"
    assert info["artist"] == "Existing Artist"
    assert info["album"] == "Existing Album"
    assert info["genres"] == ["Indie"]
    assert info["release_year"] == 2018
    updated = db.get_track(tid)
    assert updated["artist"] == "Existing Artist"
    assert updated["album"] == "Existing Album"


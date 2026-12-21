"""Tests for tiered metadata enrichment, scoring, thresholds, cover art, and tag locking."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any, Callable
from unittest.mock import MagicMock

import pytest
import requests

from playlist_sync.db import LibraryDB
from playlist_sync.enrich import (
    AcoustIDSetupError,
    backfill_missing_cover_art,
    enrich_track,
    enrich_tracks_batch,
    lookup_acoustid,
    lookup_musicbrainz_recording,
    resolve_cover_art,
    resolve_cover_art_with_source,
    score_candidate,
    search_musicbrainz,
)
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


def _install_fake_acoustid(
    monkeypatch: pytest.MonkeyPatch,
    match_impl: Callable[..., Any],
) -> MagicMock:
    """Install a fake `acoustid` module and fake `fpcalc` on PATH for offline tests."""
    class _NoBackendError(Exception):
        pass

    class _FingerprintGenerationError(Exception):
        pass

    class _WebServiceError(Exception):
        pass

    fake_mod = types.ModuleType("acoustid")
    fake_mod.NoBackendError = _NoBackendError  # type: ignore[attr-defined]
    fake_mod.FingerprintGenerationError = _FingerprintGenerationError  # type: ignore[attr-defined]
    fake_mod.WebServiceError = _WebServiceError  # type: ignore[attr-defined]
    match_mock = MagicMock(side_effect=match_impl)
    fake_mod.match = match_mock  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "acoustid", fake_mod)
    monkeypatch.setattr("playlist_sync.enrich.shutil.which", lambda name: "/usr/bin/fpcalc" if name == "fpcalc" else None)
    monkeypatch.setattr("playlist_sync.enrich._acoustid_limiter.wait", lambda: None)
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    return match_mock


def test_acoustid_runs_first_enriches_from_mb_and_skips_text_search(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mp3_path = make_mp3(lib_dir / "mystery_track.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id="yta1", file_path="mystery_track.mp3", source="youtube",
            status="active", position=1,
        )
        db.set_setting("acoustid_api_key", "test-acoustid-key")

    match_mock = _install_fake_acoustid(
        monkeypatch,
        lambda *_a, **_kw: [(0.96, "mbid-123", "Raw Title", "Raw Artist")],
    )
    art_bytes = make_jpeg_bytes(400, 400)
    requested_urls: list[str] = []
    sess = MagicMock()

    def _get(url: str, **_kwargs: Any) -> MagicMock:
        requested_urls.append(url)
        resp = MagicMock()
        if "/ws/2/recording/mbid-123" in url:
            resp.status_code = 200
            resp.json.return_value = {
                "id": "mbid-123",
                "title": "Canonical Title",
                "length": 215000,
                "artist-credit": [{"artist": {"name": "Canonical Artist"}}],
                "genres": [{"name": "Synthpop"}],
                "releases": [
                    {
                        "id": "rel-123",
                        "title": "Canonical Album",
                        "status": "Official",
                        "release-group": {
                            "id": "rg-123",
                            "primary-type": "Album",
                            "first-release-date": "1985-04-01",
                        },
                    }
                ],
            }
        elif "/release/rel-123/front-500" in url:
            resp.status_code = 200
            resp.content = art_bytes
        else:
            resp.status_code = 404
            resp.content = b""
        return resp

    sess.get.side_effect = _get

    status = enrich_track(db, db.get_track(tid), session=sess)

    assert status == "auto_tagged"
    assert match_mock.call_count == 1
    assert match_mock.call_args.kwargs.get("meta") == "recordings"
    assert any("/ws/2/recording/mbid-123?inc=artists+releases+release-groups+genres+tags&fmt=json" in u for u in requested_urls)
    assert not any("/ws/2/recording/?query=" in u for u in requested_urls)

    updated = db.get_track(tid)
    assert updated["title"] == "Canonical Title"
    assert updated["artist"] == "Canonical Artist"
    assert updated["album"] == "Canonical Album"
    assert updated["release_year"] == 1985  # fell back to release-group.first-release-date
    assert updated["genres"] == ["Synthpop"]
    assert updated["enrichment_confidence"] == 0.96
    assert updated["enrichment_error"] is None
    assert read_mp3_info(mp3_path)["has_art"] is True


def test_acoustid_medium_confidence_enriches_and_merges_with_mb_search(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_mp3(lib_dir / "Artist - Song.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id="yta2", file_path="Artist - Song.mp3", source="youtube",
            status="active", position=1, duration_sec=200.0,
        )
        db.set_setting("acoustid_api_key", "test-acoustid-key")

    _install_fake_acoustid(
        monkeypatch,
        lambda *_a, **_kw: [
            (0.75, "mbid-dup", "Song", "Artist"),
            (0.70, "mbid-2", "Song Alt", "Artist"),
        ],
    )
    requested_urls: list[str] = []
    sess = MagicMock()

    def _get(url: str, **_kwargs: Any) -> MagicMock:
        requested_urls.append(url)
        resp = MagicMock()
        if "/ws/2/recording/mbid-dup" in url:
            resp.status_code = 200
            resp.json.return_value = {
                "id": "mbid-dup",
                "title": "Song",
                "length": 200000,
                "artist-credit": [{"artist": {"name": "Artist"}}],
                "genres": [{"name": "Indie Rock"}],
                "releases": [
                    {
                        "id": "rel-dup",
                        "title": "Dup Album",
                        "status": "Official",
                        "date": "2010-01-01",
                        "release-group": {"id": "rg-dup", "primary-type": "Album"},
                    }
                ],
            }
        elif "/ws/2/recording/mbid-2" in url:
            resp.status_code = 200
            resp.json.return_value = {
                "id": "mbid-2",
                "title": "Song Alt",
                "length": 205000,
                "artist-credit": [{"artist": {"name": "Artist"}}],
                "releases": [],
            }
        elif "/ws/2/recording/?query=" in url:
            resp.status_code = 200
            resp.json.return_value = {
                "recordings": [
                    {
                        "id": "mbid-dup",
                        "title": "Song (Live)",  # version mismatch keeps score below auto
                        "length": 200000,
                        "artist-credit": [{"artist": {"name": "Artist"}}],
                        "releases": [],
                    }
                ]
            }
        else:
            resp.status_code = 404
            resp.content = b""
        return resp

    sess.get.side_effect = _get

    status = enrich_track(db, db.get_track(tid), session=sess)

    assert status == "pending_review"
    assert any("/ws/2/recording/?query=" in u for u in requested_urls)
    reviews = db.get_pending_reviews()
    cands = reviews[0]["candidates"]
    mbids = [c["mb_recording_id"] for c in cands]
    assert mbids.count("mbid-dup") == 1  # deduplicated
    top = cands[0]
    assert top["provider"] == "acoustid"
    assert top["candidate_album"] == "Dup Album"
    assert top["candidate_year"] == 2010
    assert top["candidate_genres"] == ["Indie Rock"]
    assert top["score_breakdown"]["mb_enriched"] is True
    assert top["score_breakdown"]["fallback_cover_art_url"].endswith("/release-group/rg-dup/front-500")


def test_acoustid_mb_lookup_404_retains_acoustid_candidate(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_mp3(lib_dir / "track404.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id=None, file_path="track404.mp3", source="manual",
            status="active", position=1,
        )
        db.set_setting("acoustid_api_key", "test-acoustid-key")

    _install_fake_acoustid(
        monkeypatch,
        lambda *_a, **_kw: [(0.92, "missing-mbid", "AcoustID Title", "AcoustID Artist")],
    )
    sess = MagicMock()
    sess.get.return_value = MagicMock(status_code=404, content=b"")

    status = enrich_track(db, db.get_track(tid), session=sess)

    assert status == "auto_tagged"
    updated = db.get_track(tid)
    assert updated["title"] == "AcoustID Title"
    assert updated["artist"] == "AcoustID Artist"


def test_acoustid_mb_lookup_503_still_auto_tags_with_acoustid_fallback(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mp3_path = make_mp3(lib_dir / "track503.mp3", frames=120)
    write_mp3_tags(mp3_path, album="Local Album", release_year=2001)
    with db.transaction():
        tid = db.insert_track(
            youtube_id=None, file_path="track503.mp3", source="manual",
            status="active", position=1, album="Local Album", release_year=2001,
        )
        db.set_setting("acoustid_api_key", "test-acoustid-key")

    _install_fake_acoustid(
        monkeypatch,
        lambda *_a, **_kw: [(0.95, "mbid-503", "FP Title", "FP Artist")],
    )
    monkeypatch.setattr("playlist_sync.enrich.time.sleep", lambda _s: None)
    sess = MagicMock()
    sess.get.return_value = MagicMock(status_code=503, content=b"")

    status = enrich_track(db, db.get_track(tid), session=sess)

    assert status == "auto_tagged"
    updated = db.get_track(tid)
    assert updated["title"] == "FP Title"
    assert updated["artist"] == "FP Artist"
    assert updated["album"] == "Local Album"
    assert updated["release_year"] == 2001
    assert updated["enrichment_error"] is None
    tags = read_mp3_info(mp3_path)
    assert tags["album"] == "Local Album"
    assert tags["release_year"] == 2001


def test_acoustid_error_trips_breaker_and_falls_through_to_mb_search(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    track_ids = []
    for i in range(5):
        make_mp3(lib_dir / f"AcFail{i}.mp3", frames=120)
        with db.transaction():
            tid = db.insert_track(
                youtube_id=None, file_path=f"AcFail{i}.mp3", source="manual",
                status="active", position=i + 1,
            )
            track_ids.append(tid)
    with db.transaction():
        db.set_setting("acoustid_api_key", "test-acoustid-key")

    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise sys.modules["acoustid"].WebServiceError("API down")

    match_mock = _install_fake_acoustid(monkeypatch, _boom)
    sess = _no_mb_session()

    tracks = [db.get_track(tid) for tid in track_ids]
    statuses = enrich_tracks_batch(db, tracks, session=sess, use_gemini=False)

    assert match_mock.call_count == 3  # breaker tripped after 3 failures
    assert all(statuses[tid] == "fallback_retry" for tid in track_ids)
    assert "circuit breaker" in (db.get_track(track_ids[-1])["enrichment_error"] or "").lower()
    # Tier 3 MusicBrainz search still ran for all 5 tracks
    assert sess.get.call_count == 5


def test_acoustid_setup_error_fails_loudly_when_key_set(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_mp3(lib_dir / "NoFpcalc.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id=None, file_path="NoFpcalc.mp3", source="manual",
            status="active", position=1,
        )
        db.set_setting("acoustid_api_key", "test-acoustid-key")

    monkeypatch.setattr("playlist_sync.enrich.shutil.which", lambda _name: None)

    with pytest.raises(AcoustIDSetupError, match="fpcalc"):
        enrich_tracks_batch(db, [db.get_track(tid)], session=_no_mb_session(), use_gemini=False)

    # Offline mode skips the AcoustID setup check completely
    assert enrich_track(db, db.get_track(tid), offline=True) == "fallback_retry"


def test_acoustid_fingerprint_error_skips_track_without_tripping_breaker(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    track_ids = []
    for i in range(4):
        make_mp3(lib_dir / f"BadFp{i}.mp3", frames=120)
        with db.transaction():
            tid = db.insert_track(
                youtube_id=None, file_path=f"BadFp{i}.mp3", source="manual",
                status="active", position=i + 1,
            )
            track_ids.append(tid)
    with db.transaction():
        db.set_setting("acoustid_api_key", "test-acoustid-key")

    def _corrupt(*_a: Any, **_kw: Any) -> Any:
        raise sys.modules["acoustid"].FingerprintGenerationError("bad audio")

    match_mock = _install_fake_acoustid(monkeypatch, _corrupt)
    tracks = [db.get_track(tid) for tid in track_ids]
    statuses = enrich_tracks_batch(db, tracks, session=_no_mb_session(), use_gemini=False)

    assert match_mock.call_count == 4  # never tripped breaker
    assert all(statuses[tid] == "fallback_only" for tid in track_ids)


def test_lookup_musicbrainz_recording_retries_503_and_handles_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    sleep = MagicMock()
    monkeypatch.setattr("playlist_sync.enrich.time.sleep", sleep)

    sess = MagicMock()
    ok = MagicMock(status_code=200)
    ok.json.return_value = {"id": "rec-1", "title": "Song"}
    sess.get.side_effect = [MagicMock(status_code=503), ok]

    rec = lookup_musicbrainz_recording("rec-1", max_attempts=2, session=sess)
    assert rec == {"id": "rec-1", "title": "Song"}
    assert sess.get.call_count == 2
    assert sleep.call_count == 1

    sess_404 = MagicMock()
    sess_404.get.return_value = MagicMock(status_code=404)
    assert lookup_musicbrainz_recording("missing", session=sess_404) is None


def test_acoustid_dedupes_duplicate_mbids_and_fills_empty_title(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mp3_path = make_mp3(lib_dir / "dedupe.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id=None, file_path="dedupe.mp3", source="manual",
            status="active", position=1,
        )
        db.set_setting("acoustid_api_key", "test-acoustid-key")

    _install_fake_acoustid(
        monkeypatch,
        lambda *_a, **_kw: [
            (0.89, "same-mbid", None, None),
            (0.94, "same-mbid", "", ""),
            (0.91, "ghost-mbid", "", ""),  # MB returns no title -> dropped
        ],
    )
    cands = lookup_acoustid(mp3_path, "test-acoustid-key")
    assert [c["mb_recording_id"] for c in cands] == ["same-mbid", "ghost-mbid"]
    assert cands[0]["score"] == 0.94

    mb_calls: list[str] = []
    sess = MagicMock()

    def _get(url: str, **_kwargs: Any) -> MagicMock:
        mb_calls.append(url)
        resp = MagicMock()
        if "/recording/same-mbid" in url:
            resp.status_code = 200
            resp.json.return_value = {
                "id": "same-mbid",
                "title": "MB Filled Title",
                "artist-credit": [{"artist": {"name": "MB Artist"}}],
                "releases": [],
            }
        else:
            resp.status_code = 404
            resp.content = b""
        return resp

    sess.get.side_effect = _get
    status = enrich_track(db, db.get_track(tid), session=sess)
    assert status == "auto_tagged"
    assert len(mb_calls) == 1  # only top 1 enriched when >= auto_threshold
    assert db.get_track(tid)["title"] == "MB Filled Title"
    assert db.get_track(tid)["artist"] == "MB Artist"


def test_resolve_cover_art_release_then_release_group_then_yt_thumb() -> None:
    rel_url = "https://coverartarchive.org/release/rel-1/front-500"
    rg_url = "https://coverartarchive.org/release-group/rg-1/front-500"
    yt_url = "https://img.youtube.com/vi/abc/maxresdefault.jpg"
    rg_bytes = make_jpeg_bytes(300, 300, color=(10, 200, 30))
    yt_bytes = make_jpeg_bytes(640, 360, color=(200, 10, 10))

    # Release 404 -> falls back to release-group cover before YT thumb
    calls: list[str] = []
    sess = MagicMock()

    def _get(url: str, **_kwargs: Any) -> MagicMock:
        calls.append(url)
        if url == rg_url:
            return MagicMock(status_code=200, content=rg_bytes)
        if url == yt_url:
            return MagicMock(status_code=200, content=yt_bytes)
        return MagicMock(status_code=404, content=b"")

    sess.get.side_effect = _get

    result = resolve_cover_art(
        {"has_art": False}, rel_url, yt_url, fallback_catalog_cover_url=rg_url, session=sess
    )
    assert result is not None
    assert calls == [rel_url, rg_url]  # never touched YT thumb

    # Existing embedded art is never overwritten
    calls.clear()
    assert (
        resolve_cover_art(
            {"has_art": True}, rel_url, yt_url, fallback_catalog_cover_url=rg_url, session=sess
        )
        is None
    )
    assert calls == []


def test_acoustid_miss_mb_miss_gemini_match_goes_to_review_first(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_mp3(lib_dir / "unknown.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id="ytall", file_path="unknown.mp3", source="youtube",
            status="active", position=1,
        )
        db.set_setting("acoustid_api_key", "test-acoustid-key")
        db.set_setting("gemini_api_key", "fake-gemini-key")

    _install_fake_acoustid(monkeypatch, lambda *_a, **_kw: [])
    monkeypatch.setattr(
        "playlist_sync.enrich.query_gemini_batch",
        lambda items, **_kw: {
            items[0].item_id: GeminiMatchResult(
                item_id=items[0].item_id,
                match_status="match",
                title="Gemini Song",
                artists=["Gemini Artist"],
                confidence=0.5,
            )
        },
    )

    status = enrich_track(db, db.get_track(tid), session=_no_mb_session())
    assert status == "pending_review"
    cands = db.get_pending_reviews()[0]["candidates"]
    assert cands[0]["provider"] == "gemini"
    assert cands[0]["candidate_title"] == "Gemini Song"


def test_acoustid_high_confidence_mb_fail_uses_gemini_only_for_missing_metadata(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mp3_path = make_mp3(lib_dir / "messy_filename.mp3", frames=120)
    write_mp3_tags(mp3_path, album="Existing Album", genres=["Pop"])
    with db.transaction():
        tid = db.insert_track(
            youtube_id=None, file_path="messy_filename.mp3", source="manual",
            status="active", position=1,
        )
        db.set_setting("acoustid_api_key", "test-acoustid-key")
        db.set_setting("gemini_api_key", "fake-gemini-key")

    _install_fake_acoustid(
        monkeypatch,
        lambda *_a, **_kw: [(0.95, "mbid-503", "AcoustID Title", "AcoustID Artist")],
    )
    sess = MagicMock()
    sess.get.return_value = MagicMock(status_code=503, content=b"")

    captured_inputs: list[Any] = []

    def _fake_query(items: Any, **_kw: Any) -> dict[str, GeminiMatchResult]:
        captured_inputs.extend(items)
        return {
            items[0].item_id: GeminiMatchResult(
                item_id=items[0].item_id,
                match_status="match",
                title="Gemini Override Title",
                artists=["Gemini Override Artist"],
                album="Gemini Album",
                genres=["Synthpop", "pop"],
                release_year=1987,
                confidence=0.95,
            )
        }

    monkeypatch.setattr("playlist_sync.enrich.query_gemini_batch", _fake_query)

    status = enrich_track(db, db.get_track(tid), session=sess)

    assert status == "auto_tagged"
    assert len(captured_inputs) == 1
    assert captured_inputs[0].cleaned_title == "AcoustID Title"
    assert captured_inputs[0].artist_candidates == ["AcoustID Artist"]

    updated = db.get_track(tid)
    assert updated["title"] == "AcoustID Title"
    assert updated["artist"] == "AcoustID Artist"
    assert updated["album"] == "Existing Album"  # existing local album preserved
    assert updated["release_year"] == 1987  # missing year filled from Gemini
    assert updated["genres"] == ["Synthpop", "Pop"]  # merged & deduplicated
    assert updated["enrichment_source"] == "acoustid"
    assert updated["enrichment_provenance"] == {
        "match": "acoustid",
        "providers": ["acoustid", "existing_tags", "gemini"],
        "gemini_model": "gemini-4-helium",
        "fields": {
            "title": "acoustid",
            "artist": "acoustid",
            "album": "existing_tags",
            "year": "gemini",
            "genres": ["gemini", "existing_tags"],
            "cover": None,
        },
    }

    tags = read_mp3_info(mp3_path)
    assert tags["title"] == "AcoustID Title"
    assert tags["artist"] == "AcoustID Artist"
    assert tags["album"] == "Existing Album"
    assert tags["release_year"] == 1987
    assert tags["genres"] == ["Synthpop", "Pop"]


def test_acoustid_high_confidence_mb_fail_batch_fills_all_missing_fields_and_survives_gemini_error(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mp3_ok = make_mp3(lib_dir / "batch_ok.mp3", frames=120)
    mp3_err = make_mp3(lib_dir / "batch_err.mp3", frames=120)
    with db.transaction():
        tid_ok = db.insert_track(
            youtube_id=None, file_path="batch_ok.mp3", source="manual", status="active", position=1,
        )
        tid_err = db.insert_track(
            youtube_id=None, file_path="batch_err.mp3", source="manual", status="active", position=2,
        )
        db.set_setting("acoustid_api_key", "test-acoustid-key")
        db.set_setting("gemini_api_key", "fake-gemini-key")

    def _match(_api_key: str, fp: str, *_a: Any, **_kw: Any) -> list[tuple[float, str, str, str]]:
        if "batch_ok" in fp:
            return [(0.96, "mbid-ok", "FP Ok Title", "FP Ok Artist")]
        return [(0.94, "mbid-err", "FP Err Title", "FP Err Artist")]

    _install_fake_acoustid(monkeypatch, _match)
    sess = MagicMock()
    sess.get.return_value = MagicMock(status_code=503, content=b"")

    captured: list[Any] = []

    def _fake_resolve(items: Any, **_kw: Any) -> GeminiBatchOutcome:
        captured.extend(items)
        return GeminiBatchOutcome(
            results={
                str(tid_ok): GeminiMatchResult(
                    item_id=str(tid_ok),
                    match_status="match",
                    title="Wrong Title",
                    artists=["Wrong Artist"],
                    album="Backfilled Album",
                    genres=["Electronic"],
                    release_year=2004,
                    confidence=0.9,
                )
            },
            errors=["timeout for item 2"],
            failed_item_ids={str(tid_err)},
        )

    monkeypatch.setattr("playlist_sync.enrich.resolve_batches", _fake_resolve)

    statuses = enrich_tracks_batch(
        db, [db.get_track(tid_ok), db.get_track(tid_err)], session=sess
    )

    assert statuses[tid_ok] == "auto_tagged"
    assert statuses[tid_err] == "auto_tagged"
    assert {i.cleaned_title for i in captured} == {"FP Ok Title", "FP Err Title"}

    ok = db.get_track(tid_ok)
    assert ok["title"] == "FP Ok Title"
    assert ok["artist"] == "FP Ok Artist"
    assert ok["album"] == "Backfilled Album"
    assert ok["genres"] == ["Electronic"]
    assert ok["release_year"] == 2004

    err = db.get_track(tid_err)
    assert err["title"] == "FP Err Title"
    assert err["artist"] == "FP Err Artist"
    assert read_mp3_info(mp3_ok)["album"] == "Backfilled Album"
    assert read_mp3_info(mp3_err)["title"] == "FP Err Title"


def test_acoustid_medium_confidence_mb_fail_enriches_review_candidate_with_gemini_metadata(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_mp3(lib_dir / "medium_mb_fail.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id=None, file_path="medium_mb_fail.mp3", source="manual",
            status="active", position=1,
        )
        db.set_setting("acoustid_api_key", "test-acoustid-key")
        db.set_setting("gemini_api_key", "fake-gemini-key")

    _install_fake_acoustid(
        monkeypatch,
        lambda *_a, **_kw: [(0.75, "mbid-mid", "AcoustID Mid Title", "AcoustID Mid Artist")],
    )
    sess = MagicMock()
    sess.get.return_value = MagicMock(status_code=503, content=b"")

    captured: list[Any] = []

    def _fake_query(items: Any, **_kw: Any) -> dict[str, GeminiMatchResult]:
        captured.extend(items)
        return {
            items[0].item_id: GeminiMatchResult(
                item_id=items[0].item_id,
                match_status="match",
                title="Different Gemini Title",
                artists=["Different Gemini Artist"],
                album="Gemini Mid Album",
                genres=["Indie"],
                release_year=2015,
                confidence=0.88,
            )
        }

    monkeypatch.setattr("playlist_sync.enrich.query_gemini_batch", _fake_query)

    status = enrich_track(db, db.get_track(tid), session=sess)

    assert status == "pending_review"
    assert len(captured) == 1
    assert captured[0].cleaned_title == "AcoustID Mid Title"
    assert captured[0].artist_candidates == ["AcoustID Mid Artist"]

    cands = db.get_pending_reviews()[0]["candidates"]
    top = cands[0]
    assert top["provider"] == "acoustid"
    assert top["candidate_title"] == "AcoustID Mid Title"
    assert top["candidate_artist"] == "AcoustID Mid Artist"
    assert top["candidate_album"] == "Gemini Mid Album"
    assert top["candidate_genres"] == ["Indie"]
    assert top["candidate_year"] == 2015
    assert top["score_breakdown"]["gemini_enriched"] is True
    assert top["score_breakdown"]["mb_enriched"] is False


def test_acoustid_plus_musicbrainz_auto_tag_records_per_field_provenance(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_mp3(lib_dir / "track.mp3", frames=120)
    yt_thumb = "https://img.youtube.com/vi/ytam/hqdefault.jpg"
    with db.transaction():
        tid = db.insert_track(
            youtube_id="ytam", file_path="track.mp3", source="youtube",
            status="active", position=1, raw_yt_thumbnail=yt_thumb,
        )
        db.set_setting("acoustid_api_key", "test-acoustid-key")

    _install_fake_acoustid(
        monkeypatch,
        lambda *_a, **_kw: [(0.94, "rec-mb-1", "Raw AcoustID Title", "Raw AcoustID Artist")],
    )

    yt_jpeg = make_jpeg_bytes(640, 360, color=(20, 40, 200))
    sess = MagicMock()

    def _get(url: str, **_kwargs: Any) -> MagicMock:
        if "/recording/rec-mb-1" in url:
            return MagicMock(
                status_code=200,
                json=lambda: {
                    "id": "rec-mb-1",
                    "title": "MB Canonical Title",
                    "length": 180000,
                    "artist-credit": [{"artist": {"name": "MB Canonical Artist"}}],
                    "genres": [{"name": "electronic"}],
                    "releases": [
                        {
                            "id": "rel-mb-1",
                            "title": "MB Album",
                            "status": "Official",
                            "date": "2020-05-01",
                            "release-group": {"id": "rg-mb-1", "primary-type": "Album"},
                        }
                    ],
                },
            )
        if url == yt_thumb:
            return MagicMock(status_code=200, content=yt_jpeg)
        return MagicMock(status_code=404, content=b"")

    sess.get.side_effect = _get

    status = enrich_track(
        db,
        db.get_track(tid),
        yt_meta={"title": "YT Title", "genres": ["Dance"], "thumbnail": yt_thumb},
        session=sess,
    )
    assert status == "auto_tagged"
    updated = db.get_track(tid)
    assert updated["enrichment_source"] == "acoustid"
    assert updated["enrichment_provenance"] == {
        "match": "acoustid",
        "providers": ["acoustid", "musicbrainz", "youtube"],
        "fields": {
            "title": "musicbrainz",
            "artist": "musicbrainz",
            "album": "musicbrainz",
            "year": "musicbrainz",
            "genres": ["youtube", "musicbrainz"],
            "cover": "youtube",
        },
    }


def test_fallback_only_records_youtube_provenance(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
) -> None:
    make_mp3(lib_dir / "Artist - Fallback Song.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id="ytfb", file_path="Artist - Fallback Song.mp3", source="youtube",
            status="active", position=1, raw_yt_title="Artist - Fallback Song",
        )

    status = enrich_track(db, db.get_track(tid), session=_no_mb_session())
    assert status == "fallback_only"
    updated = db.get_track(tid)
    assert updated["enrichment_source"] == "youtube"
    assert updated["enrichment_provenance"] == {
        "match": "youtube",
        "providers": ["youtube"],
        "fields": {
            "title": "youtube",
            "artist": "youtube",
            "album": None,
            "year": None,
            "genres": [],
            "cover": None,
        },
    }


def test_enrich_tracks_batch_emits_phase_events_and_updated_progress_metadata(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    make_mp3(lib_dir / "Artist - Track A [Official Video].mp3", frames=120)
    make_mp3(lib_dir / "Track B.mp3", frames=120)
    with db.transaction():
        tid_a = db.insert_track(
            youtube_id="yta",
            file_path="Artist - Track A [Official Video].mp3",
            source="youtube",
            status="active",
            position=1,
            raw_yt_title="Artist - Track A [Official Video]",
        )
        tid_b = db.insert_track(
            youtube_id="ytb",
            file_path="Track B.mp3",
            source="youtube",
            status="active",
            position=2,
            raw_yt_title="Track B",
        )
        db.set_setting("gemini_api_key", "fake-key")

    def _fake_mb(title: str, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        if "Track A" in title:
            return [
                {
                    "provider": "musicbrainz",
                    "mb_recording_id": "mb-a",
                    "mb_release_id": "rel-a",
                    "candidate_title": "Track A",
                    "candidate_artist": "Real Artist",
                    "candidate_album": "Debut Album",
                    "candidate_genres": ["Electronic"],
                    "candidate_year": 2020,
                    "candidate_duration_sec": 3.0,
                    "cover_art_url": None,
                    "score": 0.95,
                    "score_breakdown": {
                        "title_sim": 1.0,
                        "field_sources": {
                            "title": "musicbrainz",
                            "artist": "musicbrainz",
                            "album": "musicbrainz",
                            "year": "musicbrainz",
                            "genres": ["musicbrainz"],
                        },
                    },
                }
            ]
        return []

    def _fake_resolve(items: Any, **_kwargs: Any) -> GeminiBatchOutcome:
        return GeminiBatchOutcome(
            results={
                item.item_id: GeminiMatchResult(
                    item_id=item.item_id,
                    match_status="match",
                    title="Track B (Original)",
                    artists=["Artist B"],
                    confidence=0.82,
                )
                for item in items
            }
        )

    monkeypatch.setattr("playlist_sync.enrich.search_musicbrainz", _fake_mb)
    monkeypatch.setattr("playlist_sync.enrich.resolve_batches", _fake_resolve)

    progress_events: list[tuple[dict[str, Any], str]] = []
    phase_events: list[tuple[str, dict[str, Any]]] = []
    tracks = [db.get_track(tid_a), db.get_track(tid_b)]
    statuses = enrich_tracks_batch(
        db,
        tracks,
        session=_no_mb_session(),
        gemini_chunk_size=1,
        progress_cb=lambda t, s: progress_events.append((t, s)),
        phase_cb=lambda ev, info: phase_events.append((ev, info)),
    )

    assert statuses == {tid_a: "auto_tagged", tid_b: "pending_review"}
    event_names = [ev for ev, _ in phase_events]
    assert event_names[0] == "run_start"
    assert event_names.count("chunk_start") == 2
    assert event_names.count("chunk_done") == 2
    assert "gemini_start" in event_names
    assert "gemini_done" in event_names
    assert event_names[-1] == "run_done"

    run_done = phase_events[-1][1]
    assert run_done["counts"]["auto_tagged"] == 1
    assert run_done["counts"]["pending_review"] == 1
    assert run_done["source_counts"] == {"musicbrainz": 1, "gemini": 1}
    assert run_done["breakers_tripped"] == {}

    by_id = {t["id"]: (t, s) for t, s in progress_events}
    track_a, status_a = by_id[tid_a]
    assert status_a == "auto_tagged"
    assert track_a["artist"] == "Real Artist"
    assert track_a["title"] == "Track A"
    assert track_a["_enrichment"]["source_label"] == "musicbrainz"
    assert track_a["_enrichment"]["has_album"] is True
    assert track_a["_enrichment"]["has_year"] is True

    track_b, status_b = by_id[tid_b]
    assert status_b == "pending_review"
    assert track_b["_enrichment"]["proposed_title"] == "Track B (Original)"
    assert track_b["_enrichment"]["proposed_artist"] == "Artist B"
    assert track_b["_enrichment"]["proposed_source"] == "gemini"


def test_crop_thumbnail_square_trims_letterbox_bars() -> None:
    from io import BytesIO
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (480, 360), color=(0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle([(0, 45), (479, 314)], fill=(30, 140, 220))
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=95)

    sq_bytes = crop_thumbnail_square(buf.getvalue())
    assert sq_bytes is not None
    with Image.open(BytesIO(sq_bytes)) as out:
        assert out.size[0] == out.size[1]
        assert 260 <= out.size[0] <= 280
        # Top and bottom edges of the cropped cover should match the blue content, not black bars
        mid_x = out.size[0] // 2
        assert out.getpixel((mid_x, 5))[2] > 180
        assert out.getpixel((mid_x, out.size[1] - 6))[2] > 180


def test_resolve_cover_art_falls_back_to_ytimg_when_raw_thumb_missing() -> None:
    sd_url = "https://i.ytimg.com/vi/yt123/sddefault.jpg"
    calls: list[str] = []
    art = make_jpeg_bytes(640, 360, color=(40, 160, 80))

    sess = MagicMock()

    def _get(url: str, **_kwargs: Any) -> MagicMock:
        calls.append(url)
        if url == sd_url:
            return MagicMock(status_code=200, content=art)
        return MagicMock(status_code=404, content=b"")

    sess.get.side_effect = _get
    img, src = resolve_cover_art_with_source(
        {"has_art": False},
        None,
        None,
        youtube_id="yt123",
        session=sess,
    )
    assert img is not None
    assert src == "youtube"
    assert calls == [
        "https://i.ytimg.com/vi/yt123/maxresdefault.jpg",
        "https://i.ytimg.com/vi/yt123/sddefault.jpg",
    ]


def test_enrich_caches_ytimg_thumbnail_url_when_raw_yt_thumbnail_missing(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
) -> None:
    mp3_path = make_mp3(lib_dir / "Artist - Migrated Song.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id="ytmig",
            file_path="Artist - Migrated Song.mp3",
            source="youtube",
            status="active",
            position=1,
            raw_yt_title="Artist - Migrated Song",
            raw_yt_thumbnail=None,
        )

    yt_art = make_jpeg_bytes(1280, 720, color=(90, 50, 200))
    sess = MagicMock()

    def _get(url: str, **_kwargs: Any) -> MagicMock:
        if "musicbrainz.org" in url:
            return MagicMock(status_code=200, json=lambda: {"recordings": []})
        if url == "https://i.ytimg.com/vi/ytmig/maxresdefault.jpg":
            return MagicMock(status_code=200, content=yt_art)
        return MagicMock(status_code=404, content=b"")

    sess.get.side_effect = _get

    status = enrich_track(db, db.get_track(tid), session=sess, use_gemini=False)
    assert status == "fallback_only"
    assert read_mp3_info(mp3_path)["has_art"] is True
    updated = db.get_track(tid)
    assert updated["raw_yt_thumbnail"] == "https://i.ytimg.com/vi/ytmig/maxresdefault.jpg"
    assert updated["enrichment_provenance"]["fields"]["cover"] == "youtube"


def test_backfill_missing_cover_art_preserves_locked_tags_and_uses_mb_then_youtube(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("playlist_sync.enrich._mb_limiter.wait", lambda: None)
    p_locked = make_mp3(lib_dir / "Locked Track.mp3", frames=120)
    write_mp3_tags(p_locked, title="Custom Locked Title", artist="Locked Artist", album="Locked Album")
    p_yt = make_mp3(lib_dir / "Auto YT Track.mp3", frames=120)
    write_mp3_tags(p_yt, title="Auto YT Song", artist="YT Artist")
    p_kept = make_mp3(lib_dir / "Already Tagged.mp3", frames=120)
    write_mp3_tags(p_kept, title="Kept", cover_bytes=make_jpeg_bytes(200, 200))

    dur = read_mp3_info(p_locked)["duration_sec"]
    with db.transaction():
        tid_locked = db.insert_track(
            youtube_id="yt_lk",
            file_path="Locked Track.mp3",
            source="youtube",
            status="active",
            position=1,
            title="Custom Locked Title",
            artist="Locked Artist",
            album="Locked Album",
            duration_sec=dur,
            enrichment_status="reviewed",
            enrichment_source="manual",
            tags_locked=1,
        )
        tid_yt = db.insert_track(
            youtube_id="yt_fb",
            file_path="Auto YT Track.mp3",
            source="youtube",
            status="active",
            position=2,
            title="Auto YT Song",
            artist="YT Artist",
            duration_sec=dur,
            enrichment_status="auto_tagged",
            enrichment_source="acoustid",
            raw_yt_thumbnail=None,
        )
        tid_kept = db.insert_track(
            youtube_id="yt_kp",
            file_path="Already Tagged.mp3",
            source="youtube",
            status="active",
            position=3,
            title="Kept",
            enrichment_status="auto_tagged",
        )

    mb_art = make_jpeg_bytes(500, 500, color=(200, 40, 40))
    yt_art = make_jpeg_bytes(1280, 720, color=(40, 200, 40))
    sess = MagicMock()

    def _get(url: str, **_kwargs: Any) -> MagicMock:
        if "musicbrainz.org" in url and "Custom%20Locked%20Title" in url:
            return MagicMock(
                status_code=200,
                json=lambda: {
                    "recordings": [
                        {
                            "id": "rec-lk",
                            "title": "Custom Locked Title",
                            "length": int(round(dur * 1000)),
                            "artist-credit": [{"artist": {"name": "Locked Artist"}}],
                            "releases": [
                                {
                                    "id": "rel-lk",
                                    "title": "Different MB Album",
                                    "status": "Official",
                                    "date": "2020",
                                    "release-group": {"id": "rg-lk", "primary-type": "Album"},
                                }
                            ],
                        }
                    ]
                },
            )
        if "musicbrainz.org" in url:
            return MagicMock(status_code=200, json=lambda: {"recordings": []})
        if url == "https://coverartarchive.org/release/rel-lk/front-500":
            return MagicMock(status_code=200, content=mb_art)
        if url == "https://i.ytimg.com/vi/yt_fb/maxresdefault.jpg":
            return MagicMock(status_code=200, content=yt_art)
        return MagicMock(status_code=404, content=b"")

    sess.get.side_effect = _get

    tracks = [db.get_track(tid_locked), db.get_track(tid_yt), db.get_track(tid_kept)]
    outcomes = backfill_missing_cover_art(db, tracks, session=sess)

    assert outcomes == {
        tid_locked: "musicbrainz",
        tid_yt: "youtube",
        tid_kept: "existing_tags",
    }

    locked_tags = read_mp3_info(p_locked)
    assert locked_tags["has_art"] is True
    assert locked_tags["title"] == "Custom Locked Title"
    assert locked_tags["album"] == "Locked Album"  # existing album NOT overwritten by MB
    locked_row = db.get_track(tid_locked)
    assert locked_row["tags_locked"] == 1
    assert locked_row["enrichment_status"] == "reviewed"
    assert locked_row["enrichment_provenance"]["fields"]["cover"] == "musicbrainz"

    yt_tags = read_mp3_info(p_yt)
    assert yt_tags["has_art"] is True
    assert yt_tags["title"] == "Auto YT Song"
    yt_row = db.get_track(tid_yt)
    assert yt_row["enrichment_status"] == "auto_tagged"
    assert yt_row["raw_yt_thumbnail"] == "https://i.ytimg.com/vi/yt_fb/maxresdefault.jpg"
    assert yt_row["enrichment_provenance"]["fields"]["cover"] == "youtube"


def test_force_review_sends_auto_and_fallback_tracks_to_pending_review(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    make_mp3(lib_dir / "Artist - Perfect Song.mp3", frames=120)
    make_mp3(lib_dir / "Totally Unknown Song.mp3", frames=120)
    with db.transaction():
        tid_auto = db.insert_track(
            youtube_id=None,
            file_path="Artist - Perfect Song.mp3",
            source="manual",
            status="active",
            position=1,
            title="Perfect Song",
            artist="Artist",
        )
        tid_miss = db.insert_track(
            youtube_id=None,
            file_path="Totally Unknown Song.mp3",
            source="manual",
            status="active",
            position=2,
            title="Totally Unknown Song",
        )

    sess = MagicMock()

    def _get(url: str, **_kwargs: Any) -> MagicMock:
        if "Perfect" in url:
            return MagicMock(
                status_code=200,
                json=lambda: {
                    "recordings": [
                        {
                            "id": "rec-perf-1",
                            "title": "Perfect Song",
                            "length": 3100,
                            "artist-credit": [{"artist": {"name": "Artist"}}],
                            "releases": [
                                {
                                    "id": "rel-perf-1",
                                    "title": "Perfect Album",
                                    "status": "Official",
                                    "date": "2022-01-01",
                                }
                            ],
                        }
                    ]
                },
            )
        if "musicbrainz.org" in url:
            return MagicMock(status_code=200, json=lambda: {"recordings": []})
        return MagicMock(status_code=404, content=b"")

    sess.get.side_effect = _get

    tracks = [db.get_track(tid_auto), db.get_track(tid_miss)]
    statuses = enrich_tracks_batch(
        db, tracks, session=sess, use_gemini=False, force_review=True
    )

    assert statuses == {tid_auto: "pending_review", tid_miss: "pending_review"}
    assert db.get_track(tid_auto)["enrichment_status"] == "pending_review"
    assert db.get_track(tid_miss)["enrichment_status"] == "pending_review"

    reviews = {r["id"]: r["candidates"] for r in db.get_pending_reviews()}
    assert len(reviews[tid_auto]) == 1
    assert reviews[tid_auto][0]["candidate_title"] == "Perfect Song"
    assert reviews[tid_miss] == []


def test_enrich_track_force_review_offline_sends_to_review(
    db: LibraryDB, lib_dir: Path, make_mp3: Callable[[Path, int], Path]
) -> None:
    make_mp3(lib_dir / "Offline Track.mp3", frames=120)
    with db.transaction():
        tid = db.insert_track(
            youtube_id=None,
            file_path="Offline Track.mp3",
            source="manual",
            status="active",
            position=1,
            title="Offline Track",
        )

    status = enrich_track(db, db.get_track(tid), offline=True, force_review=True)
    assert status == "pending_review"
    assert db.get_track(tid)["enrichment_status"] == "pending_review"





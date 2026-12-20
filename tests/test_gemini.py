"""Tests for the Gemini REST client: chunking, validation, retries, and auth header."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from playlist_sync.gemini import (
    DEFAULT_CHUNK_SIZE,
    GeminiError,
    GeminiTrackInput,
    chunk_items,
    query_gemini_batch,
    resolve_batches,
)


def _make_input(item_id: str, title: str = "Song") -> GeminiTrackInput:
    return GeminiTrackInput(
        item_id=item_id,
        filename_basename=f"{title}.mp3",
        cleaned_title=title,
        artist_candidates=["Artist"],
    )


def _gemini_response(results: list[dict[str, Any]]) -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "candidates": [
            {"content": {"parts": [{"text": json.dumps({"results": results})}]}}
        ]
    }
    return resp


def test_chunk_items_splits_with_final_partial_chunk() -> None:
    items = [_make_input(str(i)) for i in range(5)]
    chunks = chunk_items(items, chunk_size=2)
    assert [len(c) for c in chunks] == [2, 2, 1]
    assert chunk_items([]) == []
    assert len(chunk_items([_make_input("1")] * DEFAULT_CHUNK_SIZE)) == 1


def test_query_gemini_batch_sends_key_only_in_header() -> None:
    items = [_make_input("1")]
    session = MagicMock()
    session.post.return_value = _gemini_response(
        [
            {
                "item_id": "1",
                "match_status": "match",
                "title": "Real Song",
                "artists": ["Real Artist"],
                "album": "Real Album",
                "genres": ["Synthpop"],
                "release_year": 1988,
                "confidence": 0.9,
            }
        ]
    )

    results = query_gemini_batch(items, api_key="secret-key", session=session)

    assert results["1"].title == "Real Song"
    assert results["1"].album == "Real Album"
    assert results["1"].genres == ["Synthpop"]
    assert results["1"].release_year == 1988
    assert results["1"].confidence == 0.9
    call = session.post.call_args
    assert call.kwargs["headers"]["x-goog-api-key"] == "secret-key"
    url = call.args[0] if call.args else call.kwargs.get("url", "")
    assert "secret-key" not in url


def test_query_gemini_batch_ignores_invalid_release_year_without_dropping_match() -> None:
    items = [_make_input("1"), _make_input("2"), _make_input("3")]
    session = MagicMock()
    session.post.return_value = _gemini_response(
        [
            {"item_id": "1", "match_status": "match", "title": "A", "release_year": "1999"},
            {"item_id": "2", "match_status": "match", "title": "B", "release_year": True},
            {"item_id": "3", "match_status": "match", "title": "C", "release_year": 999},
        ]
    )

    results = query_gemini_batch(items, api_key="k", session=session)

    assert set(results.keys()) == {"1", "2", "3"}
    assert all(results[i].release_year is None for i in ("1", "2", "3"))


def test_query_gemini_batch_rejects_malformed_items_without_raising() -> None:
    items = [_make_input("1"), _make_input("2"), _make_input("3"), _make_input("4")]
    session = MagicMock()
    session.post.return_value = _gemini_response(
        [
            {"item_id": "1", "match_status": "match", "title": "Good Song"},  # valid
            {"item_id": "unknown", "match_status": "match", "title": "X"},  # unknown id
            {"item_id": "2", "match_status": "match"},  # match with no title: inconsistent
            {"item_id": "3", "match_status": "match", "title": "Y", "confidence": float("nan")},  # non-finite
            {"item_id": "1", "match_status": "not_found"},  # duplicate of item 1
        ]
    )

    results = query_gemini_batch(items, api_key="k", session=session)

    assert set(results.keys()) == {"1"}
    assert results["1"].title == "Good Song"


def test_query_gemini_batch_retries_429_honoring_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("playlist_sync.gemini.time.sleep", lambda s: sleeps.append(s))

    rate_limited = MagicMock(status_code=429, headers={"Retry-After": "3"})
    success = _gemini_response([{"item_id": "1", "match_status": "not_found"}])
    session = MagicMock()
    session.post.side_effect = [rate_limited, success]

    results = query_gemini_batch([_make_input("1")], api_key="k", session=session)

    assert results["1"].match_status == "not_found"
    assert sleeps == [3.0]
    assert session.post.call_count == 2


def test_query_gemini_batch_raises_after_exhausted_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("playlist_sync.gemini.time.sleep", lambda _s: None)
    session = MagicMock()
    session.post.return_value = MagicMock(status_code=503, headers={})

    with pytest.raises(GeminiError, match="503"):
        query_gemini_batch([_make_input("1")], api_key="k", session=session, max_retries=2)

    assert session.post.call_count == 3


def test_query_gemini_batch_requires_api_key() -> None:
    with pytest.raises(GeminiError):
        query_gemini_batch([_make_input("1")], api_key="", session=MagicMock())


def test_query_gemini_batch_raises_on_malformed_json_content() -> None:
    session = MagicMock()
    resp = MagicMock(status_code=200)
    resp.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "not valid json"}]}}]
    }
    session.post.return_value = resp

    with pytest.raises(GeminiError):
        query_gemini_batch([_make_input("1")], api_key="k", session=session)


def test_resolve_batches_isolates_chunk_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("playlist_sync.gemini.time.sleep", lambda _s: None)
    session = MagicMock()
    failing_resp = MagicMock(status_code=503, headers={})
    ok_resp = _gemini_response([{"item_id": "2", "match_status": "not_found"}])
    session.post.side_effect = [failing_resp, failing_resp, failing_resp, ok_resp]

    items = [_make_input("1"), _make_input("2")]
    outcome = resolve_batches(items, api_key="k", chunk_size=1, session=session, max_retries=2)

    assert "1" not in outcome.results
    assert outcome.results["2"].match_status == "not_found"
    assert outcome.failed_item_ids == {"1"}
    assert outcome.circuit_open is False
    assert len(outcome.errors) == 1


def test_resolve_batches_circuit_breaker_stops_after_consecutive_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("playlist_sync.gemini.time.sleep", lambda _s: None)
    session = MagicMock()
    session.post.return_value = MagicMock(status_code=503, headers={}, text="unavailable")

    items = [_make_input("1"), _make_input("2"), _make_input("3")]
    outcome = resolve_batches(
        items,
        api_key="k",
        chunk_size=1,
        session=session,
        max_retries=1,
        max_consecutive_errors=1,
    )

    assert session.post.call_count == 2  # only chunk 1 (initial + 1 retry)
    assert outcome.circuit_open is True
    assert outcome.failed_item_ids == {"1", "2", "3"}
    assert outcome.results == {}
    assert len(outcome.errors) == 1

"""Tiered metadata enrichment pipeline: YouTube / AcoustID -> Clean -> MusicBrainz -> ID3."""

from __future__ import annotations

import difflib
import logging
import shutil
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

import requests

from playlist_sync.cleaning import (
    clean_artist_and_title,
    format_artist_tag,
    has_version_mismatch,
    normalize_genres,
    normalize_for_matching,
    strip_legacy_prefix,
)
from playlist_sync.db import LibraryDB
from playlist_sync.tagging import crop_thumbnail_square, read_mp3_info, write_mp3_tags
from playlist_sync.youtube import fetch_video_metadata

logger = logging.getLogger("playlist_sync.enrich")

MB_USER_AGENT = "PlaylistSync/0.2.0 (https://github.com/SophicalMushroom/playlist_sync)"
MB_BASE_URL = "https://musicbrainz.org/ws/2"
CAA_BASE_URL = "https://coverartarchive.org"


class RateLimiter:
    """Simple monotonic rate limiter (MusicBrainz asks for <= 1 req/sec)."""

    def __init__(self, min_interval: float = 1.05) -> None:
        self.min_interval = min_interval
        self._last_call = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_call
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_call = time.monotonic()


_mb_limiter = RateLimiter(1.05)

DEFAULT_DURATION_TOLERANCE_SEC = 60.0
# Score lost when the duration gap reaches the tolerance; scales linearly from 0
DURATION_PENALTY_MAX = 0.25


def score_candidate(
    query_title: str,
    query_artists: list[str],
    query_duration: Optional[float],
    cand_title: str,
    cand_artist: str,
    cand_duration: Optional[float],
    *,
    duration_tolerance: float = DEFAULT_DURATION_TOLERANCE_SEC,
) -> tuple[float, dict[str, Any]]:
    """Compute a 0.0-1.0 confidence score and breakdown for a candidate match."""
    q_title_norm = normalize_for_matching(query_title)
    c_title_norm = normalize_for_matching(cand_title)
    if not q_title_norm or not c_title_norm:
        return 0.0, {"reason": "empty_title"}

    # Duration gap lowers the score proportionally; only gaps beyond the tolerance are vetoed
    dur_score = 0.5
    dur_diff: Optional[float] = None
    duration_penalty = 0.0
    if query_duration is not None and cand_duration is not None:
        dur_diff = abs(query_duration - cand_duration)
        if dur_diff > duration_tolerance:
            return 0.0, {"reason": "duration_veto", "duration_diff": round(dur_diff, 2)}
        gap_ratio = dur_diff / max(duration_tolerance, 1.0)
        dur_score = 1.0 - gap_ratio
        duration_penalty = DURATION_PENALTY_MAX * gap_ratio

    title_sim = difflib.SequenceMatcher(None, q_title_norm, c_title_norm).ratio()

    if query_artists:
        q_artist_norm = normalize_for_matching(" ".join(query_artists))
        c_artist_norm = normalize_for_matching(cand_artist)
        artist_sim = difflib.SequenceMatcher(None, q_artist_norm, c_artist_norm).ratio()
        # Allow primary artist containment when guest features differ slightly
        primary_norm = normalize_for_matching(query_artists[0])
        if primary_norm and primary_norm in c_artist_norm:
            artist_sim = max(artist_sim, 0.90)
        base_score = 0.55 * title_sim + 0.35 * artist_sim + 0.10 * dur_score
    else:
        artist_sim = None
        # Without an artist query, keep max auto-confidence slightly cautious unless duration matches
        base_score = 0.80 * title_sim + 0.20 * dur_score
        if query_duration is None:
            base_score = min(base_score, 0.82)

    base_score -= duration_penalty

    version_penalty = 0.0
    if has_version_mismatch(query_title, cand_title):
        version_penalty = 0.20
        base_score = min(max(0.0, base_score - version_penalty), 0.78)

    final_score = round(max(0.0, min(1.0, base_score)), 4)
    breakdown = {
        "title_sim": round(title_sim, 3),
        "artist_sim": round(artist_sim, 3) if artist_sim is not None else None,
        "duration_diff": round(dur_diff, 2) if dur_diff is not None else None,
        "version_penalty": version_penalty,
    }
    return final_score, breakdown


def _format_mb_artist_credit(credits: list[Any]) -> list[str]:
    names: list[str] = []
    for credit in credits or []:
        if isinstance(credit, dict):
            name = (credit.get("artist") or {}).get("name") or credit.get("name")
            if name:
                names.append(str(name))
    return names


def _pick_mb_release(releases: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not releases:
        return None
    # Prefer official Album/Single releases with dates over bootlegs/compilations
    def _rank(rel: dict[str, Any]) -> tuple[int, int, str]:
        status = (rel.get("status") or "").lower()
        rg = rel.get("release-group") or {}
        primary = (rg.get("primary-type") or "").lower()
        status_rank = 0 if status == "official" else 1
        type_rank = 0 if primary == "album" else (1 if primary == "single" else 2)
        date_str = str(rel.get("date") or "9999")
        return (status_rank, type_rank, date_str)

    return sorted(releases, key=_rank)[0]


def search_musicbrainz(
    title: str,
    artists: list[str],
    duration_sec: Optional[float],
    *,
    duration_tolerance: float = DEFAULT_DURATION_TOLERANCE_SEC,
    session: Optional[requests.Session] = None,
) -> list[dict[str, Any]]:
    """Query MusicBrainz recording search and return scored candidates sorted descending."""
    if not title.strip():
        return []

    escaped_title = title.replace('"', '\\"')
    query_parts = [f'recording:"{escaped_title}"']
    if artists:
        escaped_artist = artists[0].replace('"', '\\"')
        query_parts.append(f'artist:"{escaped_artist}"')
    lucene_query = " AND ".join(query_parts)

    url = f"{MB_BASE_URL}/recording/?query={urllib.parse.quote(lucene_query)}&fmt=json&limit=8"
    sess = session or requests.Session()

    for attempt in range(4):
        _mb_limiter.wait()
        try:
            resp = sess.get(url, headers={"User-Agent": MB_USER_AGENT, "Accept": "application/json"}, timeout=12)
        except requests.RequestException as exc:
            logger.warning("MusicBrainz request error for '%s': %s", title, exc)
            return []

        if resp.status_code != 503:
            break
        if attempt == 3:
            raise requests.HTTPError(
                f"MusicBrainz returned HTTP 503 after retries for '{title}'; try again later",
                response=resp,
            )
        delay = 2 ** (attempt + 1)
        logger.warning("MusicBrainz returned HTTP 503 for '%s'; retrying in %s seconds", title, delay)
        time.sleep(delay)

    if resp.status_code != 200:
        logger.warning("MusicBrainz returned HTTP %s for '%s'", resp.status_code, title)
        return []
    try:
        payload = resp.json()
    except ValueError as exc:
        logger.warning("MusicBrainz request error for '%s': %s", title, exc)
        return []

    candidates: list[dict[str, Any]] = []
    for rec in payload.get("recordings") or []:
        rec_title = rec.get("title") or ""
        rec_artists = _format_mb_artist_credit(rec.get("artist-credit") or [])
        rec_artist_str = format_artist_tag(rec_artists)
        rec_dur = (rec["length"] / 1000.0) if rec.get("length") else None

        score, breakdown = score_candidate(
            title,
            artists,
            duration_sec,
            rec_title,
            rec_artist_str,
            rec_dur,
            duration_tolerance=duration_tolerance,
        )
        if score <= 0.0:
            continue

        rel = _pick_mb_release(rec.get("releases") or [])
        rel_id = rel.get("id") if rel else None
        rel_title = rel.get("title") if rel else None
        rel_date = str((rel or {}).get("date") or "")
        rel_year = int(rel_date[:4]) if len(rel_date) >= 4 and rel_date[:4].isdigit() else None
        raw_genres = rec.get("genres") or rec.get("tags") or []
        if isinstance(raw_genres, str):
            raw_genres = [raw_genres]
        mb_genres = normalize_genres(
            [
                value if isinstance(value, str) else value.get("name")
                for value in raw_genres
                if isinstance(value, (str, dict))
            ]
        )

        candidates.append(
            {
                "provider": "musicbrainz",
                "mb_recording_id": rec.get("id"),
                "mb_release_id": rel_id,
                "candidate_title": rec_title,
                "candidate_artist": rec_artist_str,
                "candidate_album": rel_title,
                "candidate_genres": mb_genres,
                "candidate_year": rel_year,
                "candidate_duration_sec": rec_dur,
                "cover_art_url": f"{CAA_BASE_URL}/release/{rel_id}/front-500" if rel_id else None,
                "score": score,
                "score_breakdown": breakdown,
            }
        )

    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates


def lookup_acoustid(
    filepath: Path,
    api_key: str,
    duration_sec: Optional[float] = None,
) -> list[dict[str, Any]]:
    """Optional Chromaprint/AcoustID audio fingerprint lookup when fpcalc + key are present."""
    if not api_key or not shutil.which("fpcalc"):
        return []
    try:
        import acoustid  # type: ignore[import-not-found]
    except ImportError:
        return []

    try:
        results = acoustid.match(api_key, str(filepath), meta="recordings releases")
    except Exception as exc:
        logger.debug("AcoustID lookup failed for %s: %s", filepath.name, exc)
        return []

    candidates: list[dict[str, Any]] = []
    for match_score, recording_id, rec_title, rec_artist in results:
        if not rec_title:
            continue
        parsed = clean_artist_and_title(rec_title, known_artist=rec_artist)
        candidates.append(
            {
                "provider": "acoustid",
                "mb_recording_id": recording_id,
                "mb_release_id": None,
                "candidate_title": parsed.title,
                "candidate_artist": format_artist_tag(parsed.artists),
                "candidate_album": None,
                "candidate_genres": [],
                "candidate_year": None,
                "candidate_duration_sec": duration_sec,
                "cover_art_url": None,
                "score": round(float(match_score), 4),
                "score_breakdown": {"acoustid_score": round(float(match_score), 4)},
            }
        )
    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates


def download_cover_art(
    cover_art_url: Optional[str],
    fallback_thumb_url: Optional[str],
    *,
    session: Optional[requests.Session] = None,
) -> Optional[bytes]:
    """Fetch official release cover art or fall back to center-cropped square YouTube thumbnail."""
    sess = session or requests.Session()
    headers = {"User-Agent": MB_USER_AGENT}

    for url in (cover_art_url, fallback_thumb_url):
        if not url:
            continue
        try:
            resp = sess.get(url, headers=headers, timeout=12)
            if resp.status_code == 200 and resp.content:
                cropped = crop_thumbnail_square(resp.content)
                if cropped:
                    return cropped
        except Exception as exc:
            logger.debug("Cover art fetch failed for %s: %s", url, exc)
    return None


def enrich_track(
    db: LibraryDB,
    track: dict[str, Any],
    *,
    yt_meta: Optional[dict[str, Any]] = None,
    fetch_yt_if_missing: bool = False,
    session: Optional[requests.Session] = None,
) -> str:
    """Run the tiered metadata enrichment pipeline for one track.

    Returns the resulting enrichment status:
      'skipped_locked', 'auto_tagged', 'pending_review', or 'fallback_only'.
    """
    if track.get("tags_locked"):
        return "skipped_locked"

    rel_path = track.get("file_path")
    if not rel_path:
        return "skipped_locked"
    mp3_path = db.library_path / rel_path
    if not mp3_path.exists():
        return "skipped_locked"

    mp3_info = read_mp3_info(mp3_path)
    duration_sec = track.get("duration_sec") or mp3_info.get("duration_sec")

    # Tier 1: Extract source metadata (YouTube JSON and/or existing ID3 + filename)
    if yt_meta is None and fetch_yt_if_missing and track.get("youtube_id"):
        cookies_browser = db.get_setting("cookies_browser", "firefox")
        try:
            yt_meta = fetch_video_metadata(track["youtube_id"], cookies_browser=cookies_browser)
        except Exception as exc:
            logger.warning("Could not fetch YouTube metadata for %s: %s", track["youtube_id"], exc)

    raw_title = (
        (yt_meta or {}).get("track")
        or (yt_meta or {}).get("title")
        or track.get("raw_yt_title")
        or mp3_info.get("title")
        or strip_legacy_prefix(mp3_path.stem)
    )
    raw_artist = (yt_meta or {}).get("artist") or mp3_info.get("artist")
    raw_album = (yt_meta or {}).get("album") or mp3_info.get("album")
    raw_year = (yt_meta or {}).get("release_year") or mp3_info.get("release_year")
    yt_genres = normalize_genres((yt_meta or {}).get("genres"))
    existing_genres = normalize_genres(track.get("genres") or mp3_info.get("genres"))
    fallback_thumb = (yt_meta or {}).get("thumbnail")
    if duration_sec is None and yt_meta:
        duration_sec = yt_meta.get("duration")

    # Tier 2: Clean strings and separate Artist (including feat.) from song Title
    parsed = clean_artist_and_title(raw_title, known_artist=raw_artist)
    fallback_title = parsed.title
    fallback_artist = format_artist_tag(parsed.artists)

    # Tier 3: Query canonical music catalog (MusicBrainz, plus optional AcoustID)
    auto_threshold = db.get_float_setting("confidence_auto", 0.88)
    review_threshold = db.get_float_setting("confidence_review", 0.60)
    dur_tol = db.get_float_setting("duration_tolerance_sec", DEFAULT_DURATION_TOLERANCE_SEC)
    acoustid_key = db.get_setting("acoustid_api_key", "") or ""

    candidates = search_musicbrainz(
        parsed.title,
        parsed.artists,
        duration_sec,
        duration_tolerance=dur_tol,
        session=session,
    )
    if (not candidates or candidates[0]["score"] < auto_threshold) and acoustid_key:
        fp_cands = lookup_acoustid(mp3_path, acoustid_key, duration_sec=duration_sec)
        if fp_cands:
            candidates = sorted(candidates + fp_cands, key=lambda c: c["score"], reverse=True)

    best = candidates[0] if candidates else None
    best_score = best["score"] if best else 0.0

    # Tier 4: Confidence gating & ID3 write
    if best is not None and best_score >= auto_threshold:
        cand_parsed = clean_artist_and_title(
            best["candidate_title"] or fallback_title,
            known_artist=best["candidate_artist"] or fallback_artist,
        )
        final_title = cand_parsed.title
        final_artist = format_artist_tag(cand_parsed.artists)
        final_album = best.get("candidate_album") or raw_album or ""
        final_genres = normalize_genres(
            yt_genres + normalize_genres(best.get("candidate_genres")) + existing_genres
        )
        final_year = best.get("candidate_year") or raw_year
        cover_bytes = download_cover_art(
            best.get("cover_art_url"), fallback_thumb, session=session
        )

        write_mp3_tags(
            mp3_path,
            title=final_title,
            artist=final_artist,
            album=final_album,
            genres=final_genres,
            release_year=final_year,
            cover_bytes=cover_bytes,
            youtube_id=track.get("youtube_id"),
            source=track.get("source"),
            clear_blank_standard=True,
        )
        with db.transaction():
            db.replace_pending_candidates(track["id"], [])
            db.update_track(
                track["id"],
                title=final_title,
                artist=final_artist or None,
                album=final_album or None,
                genres=final_genres,
                release_year=final_year,
                duration_sec=duration_sec,
                raw_yt_title=(yt_meta or {}).get("title") or track.get("raw_yt_title"),
                raw_yt_uploader=(yt_meta or {}).get("uploader") or track.get("raw_yt_uploader"),
                enrichment_status="auto_tagged",
                enrichment_confidence=best_score,
            )
        return "auto_tagged"

    # Below auto threshold: apply safe fallbacks (blank unknown Artist/Album, 1:1 cropped YT art)
    cover_bytes = None
    if not mp3_info.get("has_art") and fallback_thumb:
        cover_bytes = download_cover_art(None, fallback_thumb, session=session)
    fallback_genres = normalize_genres(yt_genres + existing_genres)

    write_mp3_tags(
        mp3_path,
        title=fallback_title,
        artist=fallback_artist,
        album=raw_album or "",
        genres=fallback_genres,
        release_year=raw_year,
        cover_bytes=cover_bytes,
        youtube_id=track.get("youtube_id"),
        source=track.get("source"),
        clear_blank_standard=True,
    )

    if best is not None and best_score >= review_threshold:
        with db.transaction():
            db.replace_pending_candidates(track["id"], candidates[:3])
            db.update_track(
                track["id"],
                title=fallback_title,
                artist=fallback_artist or None,
                album=raw_album or None,
                genres=fallback_genres,
                release_year=raw_year,
                duration_sec=duration_sec,
                raw_yt_title=(yt_meta or {}).get("title") or track.get("raw_yt_title"),
                raw_yt_uploader=(yt_meta or {}).get("uploader") or track.get("raw_yt_uploader"),
                enrichment_status="pending_review",
                enrichment_confidence=best_score,
            )
        return "pending_review"

    with db.transaction():
        db.replace_pending_candidates(track["id"], [])
        db.update_track(
            track["id"],
            title=fallback_title,
            artist=fallback_artist or None,
            album=raw_album or None,
            genres=fallback_genres,
            release_year=raw_year,
            duration_sec=duration_sec,
            raw_yt_title=(yt_meta or {}).get("title") or track.get("raw_yt_title"),
            raw_yt_uploader=(yt_meta or {}).get("uploader") or track.get("raw_yt_uploader"),
            enrichment_status="fallback_only",
            enrichment_confidence=best_score if best else None,
        )
    return "fallback_only"

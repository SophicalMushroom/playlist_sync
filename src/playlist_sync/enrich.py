"""Tiered metadata enrichment pipeline: YouTube/ID3/filename -> Clean -> AcoustID+MB -> MB Search -> Gemini -> ID3."""

from __future__ import annotations

import difflib
import logging
import math
import shutil
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from playlist_sync.cleaning import (
    ParsedMetadata,
    alternate_interpretation,
    clean_artist_and_title,
    format_artist_tag,
    has_version_mismatch,
    normalize_genres,
    normalize_for_matching,
    sanitize_metadata_text,
    strip_legacy_prefix,
)
from playlist_sync.db import DEFAULT_MUSICBRAINZ_ATTEMPTS, LibraryDB
from playlist_sync.gemini import (
    DEFAULT_CHUNK_SIZE as DEFAULT_GEMINI_CHUNK_SIZE,
    DEFAULT_GEMINI_MODEL,
    GeminiError,
    GeminiMatchResult,
    GeminiTrackInput,
    query_gemini_batch,
    resolve_batches,
)
from playlist_sync.tagging import crop_thumbnail_square, read_mp3_info, write_mp3_tags
from playlist_sync.youtube import fetch_video_metadata

logger = logging.getLogger("playlist_sync.enrich")

MB_USER_AGENT = "PlaylistSync/0.2.0 (https://github.com/SophicalMushroom/playlist_sync)"
MB_BASE_URL = "https://musicbrainz.org/ws/2"
CAA_BASE_URL = "https://coverartarchive.org"
YT_THUMBNAIL_VARIANTS = ("maxresdefault.jpg", "sddefault.jpg", "hqdefault.jpg")


class RateLimiter:
    """Simple monotonic rate limiter (MusicBrainz asks for <= 1 req/sec)."""

    def __init__(self, min_interval: float = 1.10) -> None:
        self.min_interval = min_interval
        self._last_call = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_call
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_call = time.monotonic()


_mb_limiter = RateLimiter(1.1)
_acoustid_limiter = RateLimiter(0.4)

MB_CIRCUIT_BREAKER_THRESHOLD = 3
ACOUSTID_CIRCUIT_BREAKER_THRESHOLD = 3
GEMINI_CIRCUIT_BREAKER_THRESHOLD = 1

DEFAULT_DURATION_TOLERANCE_SEC = 60.0
# Score lost when the duration gap reaches the tolerance; scales linearly from 0
DURATION_PENALTY_MAX = 0.25


class AcoustIDSetupError(RuntimeError):
    """Raised when acoustid_api_key is configured but fpcalc or pyacoustid is unavailable."""


def validate_acoustid_setup(api_key: str) -> None:
    """Validate AcoustID prerequisites when an API key is configured.

    No-op when *api_key* is empty. Raises AcoustIDSetupError with install instructions
    if ``fpcalc`` is missing from PATH or ``pyacoustid`` is not installed.
    """
    if not (api_key or "").strip():
        return
    missing: list[str] = []
    if not shutil.which("fpcalc"):
        missing.append("Chromaprint ('fpcalc' on PATH)")
    try:
        import acoustid  # noqa: F401  # type: ignore[import-not-found]
    except ImportError:
        missing.append("pyacoustid (install with 'uv sync --extra fingerprint')")
    if missing:
        raise AcoustIDSetupError(
            "AcoustID API key is configured, but required dependency is missing: "
            + " and ".join(missing)
            + ". Install the missing dependency, or clear 'acoustid_api_key' / run with --offline."
        )


@dataclass
class _CircuitBreaker:
    """Tracks consecutive transient provider failures within a single enrichment run."""

    name: str
    threshold: int
    consecutive_failures: int = 0
    last_error: Optional[str] = None
    _forced_open: bool = False

    @property
    def is_open(self) -> bool:
        return self._forced_open or (
            self.threshold > 0 and self.consecutive_failures >= self.threshold
        )

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.last_error = None
        self._forced_open = False

    def record_failure(self, error: str) -> bool:
        """Record a failure and return True if this call just tripped the breaker."""
        was_open = self.is_open
        self.consecutive_failures += 1
        self.last_error = error
        return not was_open and self.is_open

    def trip(self, error: str) -> None:
        self.last_error = error
        self._forced_open = True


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


def _mb_get_json(
    url: str,
    *,
    label: str,
    max_attempts: int,
    session: requests.Session,
) -> Optional[dict[str, Any]]:
    """Perform a rate-limited MusicBrainz GET with HTTP 503 retry logic.

    Returns parsed JSON on HTTP 200, or ``None`` on clean misses (404 / other non-200).
    Raises on exhausted 503, 429, 5xx, network errors, or invalid JSON.
    """
    if max_attempts < 1:
        raise ValueError("MusicBrainz attempts must be at least 1")

    for attempt in range(max_attempts):
        _mb_limiter.wait()
        try:
            resp = session.get(
                url,
                headers={"User-Agent": MB_USER_AGENT, "Accept": "application/json"},
                timeout=12,
            )
        except requests.RequestException as exc:
            logger.warning("MusicBrainz request error for '%s': %s", label, exc)
            raise

        if resp.status_code != 503:
            break
        if attempt == max_attempts - 1:
            raise requests.HTTPError(
                f"MusicBrainz returned HTTP 503 after {max_attempts} attempt(s) for '{label}'; try again later",
                response=resp,
            )
        delay = 2 ** (attempt + 1)
        logger.warning("MusicBrainz returned HTTP 503 for '%s'; retrying in %s seconds", label, delay)
        time.sleep(delay)

    if resp.status_code == 429 or resp.status_code >= 500:
        raise requests.HTTPError(
            f"MusicBrainz returned HTTP {resp.status_code} for '{label}'; try again later",
            response=resp,
        )
    if resp.status_code != 200:
        logger.warning("MusicBrainz returned HTTP %s for '%s'", resp.status_code, label)
        return None
    try:
        return resp.json()
    except ValueError as exc:
        logger.warning("MusicBrainz JSON error for '%s': %s", label, exc)
        raise


def _extract_mb_release_fields(rec: dict[str, Any]) -> dict[str, Any]:
    """Extract canonical release, year, genres, duration, and CAA URLs from an MB recording."""
    rel = _pick_mb_release(rec.get("releases") or [])
    rel_id = rel.get("id") if rel else None
    rel_title = rel.get("title") if rel else None
    rg = (rel or {}).get("release-group") or {}
    rg_id = rg.get("id")
    rel_date = str((rel or {}).get("date") or rg.get("first-release-date") or "")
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
    rec_dur = (rec["length"] / 1000.0) if rec.get("length") else None
    return {
        "mb_release_id": rel_id,
        "candidate_album": rel_title,
        "candidate_genres": mb_genres,
        "candidate_year": rel_year,
        "candidate_duration_sec": rec_dur,
        "cover_art_url": f"{CAA_BASE_URL}/release/{rel_id}/front-500" if rel_id else None,
        "fallback_cover_art_url": (
            f"{CAA_BASE_URL}/release-group/{rg_id}/front-500" if rg_id else None
        ),
    }


def lookup_musicbrainz_recording(
    recording_id: str,
    *,
    max_attempts: int = DEFAULT_MUSICBRAINZ_ATTEMPTS,
    session: Optional[requests.Session] = None,
) -> Optional[dict[str, Any]]:
    """Fetch canonical recording metadata (artists, releases, release-groups, genres, tags) by MBID."""
    if max_attempts < 1:
        raise ValueError("MusicBrainz attempts must be at least 1")
    mbid = (recording_id or "").strip()
    if not mbid:
        return None
    encoded_id = urllib.parse.quote(mbid, safe="")
    url = (
        f"{MB_BASE_URL}/recording/{encoded_id}"
        "?inc=artists+releases+release-groups+genres+tags&fmt=json"
    )
    sess = session or requests.Session()
    return _mb_get_json(url, label=f"recording {mbid}", max_attempts=max_attempts, session=sess)


def search_musicbrainz(
    title: str,
    artists: list[str],
    duration_sec: Optional[float],
    *,
    duration_tolerance: float = DEFAULT_DURATION_TOLERANCE_SEC,
    max_attempts: int = DEFAULT_MUSICBRAINZ_ATTEMPTS,
    session: Optional[requests.Session] = None,
) -> list[dict[str, Any]]:
    """Query MusicBrainz recording search and return scored candidates sorted descending."""
    if max_attempts < 1:
        raise ValueError("MusicBrainz attempts must be at least 1")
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
    payload = _mb_get_json(url, label=title, max_attempts=max_attempts, session=sess)
    if not payload:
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

        rel_fields = _extract_mb_release_fields(rec)
        if rel_fields["fallback_cover_art_url"]:
            breakdown["fallback_cover_art_url"] = rel_fields["fallback_cover_art_url"]

        field_sources: dict[str, Any] = {}
        if rec_title:
            field_sources["title"] = "musicbrainz"
        if rec_artist_str:
            field_sources["artist"] = "musicbrainz"
        if rel_fields["candidate_album"]:
            field_sources["album"] = "musicbrainz"
        if rel_fields["candidate_year"]:
            field_sources["year"] = "musicbrainz"
        if rel_fields["candidate_genres"]:
            field_sources["genres"] = ["musicbrainz"]
        breakdown["field_sources"] = field_sources

        candidates.append(
            {
                "provider": "musicbrainz",
                "mb_recording_id": rec.get("id"),
                "mb_release_id": rel_fields["mb_release_id"],
                "candidate_title": rec_title,
                "candidate_artist": rec_artist_str,
                "candidate_album": rel_fields["candidate_album"],
                "candidate_genres": rel_fields["candidate_genres"],
                "candidate_year": rel_fields["candidate_year"],
                "candidate_duration_sec": rec_dur,
                "cover_art_url": rel_fields["cover_art_url"],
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
    """Chromaprint/AcoustID audio fingerprint lookup.

    Raises AcoustIDSetupError if *api_key* is set but ``fpcalc`` or ``pyacoustid`` is missing.
    Returns ``[]`` on corrupt/unreadable audio (FingerprintGenerationError) without raising.
    Propagates API/network errors so callers can record retryable failures and circuit-break.
    """
    if not (api_key or "").strip():
        return []
    validate_acoustid_setup(api_key)
    import acoustid  # type: ignore[import-not-found]

    _acoustid_limiter.wait()
    try:
        results = acoustid.match(api_key, str(filepath), meta="recordings")
    except acoustid.NoBackendError as exc:
        raise AcoustIDSetupError(
            "Chromaprint ('fpcalc') backend failed to run. Ensure fpcalc is installed and on PATH."
        ) from exc
    except acoustid.FingerprintGenerationError as exc:
        logger.warning("AcoustID could not fingerprint %s: %s", filepath.name, exc)
        return []

    by_mbid: dict[str, dict[str, Any]] = {}
    without_mbid: list[dict[str, Any]] = []
    for match_score, recording_id, rec_title, rec_artist in results:
        clean_title = sanitize_metadata_text(rec_title or "")
        clean_mbid = (recording_id or "").strip() or None
        # Keep title-less hits only when a recording MBID lets Tier 2 enrich them from MusicBrainz.
        if not clean_title and not clean_mbid:
            continue
        clean_artist = sanitize_metadata_text(rec_artist or "")
        score = round(float(match_score), 4)
        field_sources: dict[str, Any] = {}
        if clean_title:
            field_sources["title"] = "acoustid"
        if clean_artist:
            field_sources["artist"] = "acoustid"
        cand = {
            "provider": "acoustid",
            "mb_recording_id": clean_mbid,
            "mb_release_id": None,
            "candidate_title": clean_title,
            "candidate_artist": clean_artist,
            "candidate_album": None,
            "candidate_genres": [],
            "candidate_year": None,
            "candidate_duration_sec": duration_sec,
            "cover_art_url": None,
            "score": score,
            "score_breakdown": {"acoustid_score": score, "field_sources": field_sources},
        }
        if clean_mbid:
            prev = by_mbid.get(clean_mbid)
            if prev is None or score > prev["score"]:
                by_mbid[clean_mbid] = cand
        else:
            without_mbid.append(cand)

    candidates = list(by_mbid.values()) + without_mbid
    candidates.sort(key=lambda c: c["score"], reverse=True)
    return candidates


def _enrich_acoustid_candidates_with_mb(
    candidates: list[dict[str, Any]],
    *,
    auto_threshold: float,
    review_threshold: float,
    mb_attempts: int,
    session: Optional[requests.Session],
    mb_breaker: Optional[_CircuitBreaker],
    provider_errors: list[str],
    track_id: Any,
) -> list[dict[str, Any]]:
    """Enrich top eligible AcoustID hits via MusicBrainz recording lookup."""
    if not candidates:
        return []

    limit = 1 if candidates[0]["score"] >= auto_threshold else 3
    enriched_count = 0

    for cand in candidates:
        mbid = cand.get("mb_recording_id")
        if not mbid or cand["score"] < review_threshold or enriched_count >= limit:
            continue
        if mb_breaker is not None and mb_breaker.is_open:
            reason = mb_breaker.last_error or "circuit breaker open"
            provider_errors.append(f"MusicBrainz skipped (circuit breaker open: {reason})")
            cand["score_breakdown"]["mb_enriched"] = False
            break

        enriched_count += 1
        try:
            rec = lookup_musicbrainz_recording(
                mbid, max_attempts=mb_attempts, session=session
            )
            if mb_breaker is not None:
                mb_breaker.record_success()
        except Exception as exc:
            msg = str(exc)
            logger.warning(
                "MusicBrainz recording lookup failed for track #%s (mbid=%s): %s",
                track_id,
                mbid,
                msg,
            )
            provider_errors.append(f"MusicBrainz: {msg}")
            if mb_breaker is not None and mb_breaker.record_failure(msg):
                logger.warning(
                    "MusicBrainz circuit breaker opened after %d consecutive failures; "
                    "skipping MusicBrainz for remaining tracks in this run",
                    mb_breaker.threshold,
                )
            cand["score_breakdown"]["mb_enriched"] = False
            continue

        if not rec:
            cand["score_breakdown"]["mb_enriched"] = False
            continue

        rel_fields = _extract_mb_release_fields(rec)
        fs = dict((cand.get("score_breakdown") or {}).get("field_sources") or {})
        cand.update(
            {
                "mb_release_id": rel_fields["mb_release_id"],
                "candidate_album": rel_fields["candidate_album"],
                "candidate_genres": rel_fields["candidate_genres"],
                "candidate_year": rel_fields["candidate_year"],
                "candidate_duration_sec": rel_fields["candidate_duration_sec"]
                or cand.get("candidate_duration_sec"),
                "cover_art_url": rel_fields["cover_art_url"],
            }
        )
        if rel_fields["candidate_album"]:
            fs["album"] = "musicbrainz"
        if rel_fields["candidate_genres"]:
            fs["genres"] = ["musicbrainz"]
        if rel_fields["candidate_year"]:
            fs["year"] = "musicbrainz"
        if rel_fields["fallback_cover_art_url"]:
            cand["score_breakdown"]["fallback_cover_art_url"] = rel_fields[
                "fallback_cover_art_url"
            ]
        mb_title = sanitize_metadata_text(rec.get("title") or "")
        if mb_title:
            cand["candidate_title"] = mb_title
            fs["title"] = "musicbrainz"
        mb_artists = _format_mb_artist_credit(rec.get("artist-credit") or [])
        if mb_artists:
            cand["candidate_artist"] = sanitize_metadata_text(format_artist_tag(mb_artists))
            fs["artist"] = "musicbrainz"
        cand["score_breakdown"]["field_sources"] = fs
        cand["score_breakdown"]["mb_enriched"] = True

    return [c for c in candidates if c.get("candidate_title")]


def _merge_candidates(
    existing: list[dict[str, Any]], incoming: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Merge candidate lists, deduplicating by mb_recording_id while keeping best score & fields."""
    by_mbid: dict[str, dict[str, Any]] = {}
    without_mbid: list[dict[str, Any]] = []

    for cand in existing + incoming:
        mbid = (cand.get("mb_recording_id") or "").strip()
        if not mbid:
            without_mbid.append(cand)
            continue
        prev = by_mbid.get(mbid)
        if prev is None:
            by_mbid[mbid] = dict(cand)
            continue
        winner, loser = (cand, prev) if cand["score"] > prev["score"] else (prev, cand)
        merged = dict(winner)
        loser_breakdown = loser.get("score_breakdown") or {}
        winner_breakdown = winner.get("score_breakdown") or {}
        merged_breakdown = dict(loser_breakdown)
        merged_breakdown.update(winner_breakdown)
        merged_fs = dict(winner_breakdown.get("field_sources") or {})
        loser_fs = dict(loser_breakdown.get("field_sources") or {})
        for field_key, cand_key in (("album", "candidate_album"), ("year", "candidate_year")):
            if not merged.get(cand_key) and loser.get(cand_key):
                merged[cand_key] = loser[cand_key]
                if loser_fs.get(field_key):
                    merged_fs[field_key] = loser_fs[field_key]
        for key in ("mb_release_id", "candidate_duration_sec", "cover_art_url"):
            if not merged.get(key) and loser.get(key):
                merged[key] = loser[key]
        if not merged.get("candidate_genres") and loser.get("candidate_genres"):
            merged["candidate_genres"] = loser["candidate_genres"]
            if loser_fs.get("genres"):
                merged_fs["genres"] = list(loser_fs["genres"])
        merged_breakdown["field_sources"] = merged_fs
        merged_providers = list(
            dict.fromkeys(
                list(loser_breakdown.get("merged_providers") or [])
                + list(winner_breakdown.get("merged_providers") or [])
                + [p for p in (winner.get("provider"), loser.get("provider")) if p]
            )
        )
        if len(merged_providers) > 1:
            merged_breakdown["merged_providers"] = merged_providers
        merged["score_breakdown"] = merged_breakdown
        if not merged["score_breakdown"].get("fallback_cover_art_url") and loser_breakdown.get(
            "fallback_cover_art_url"
        ):
            merged["score_breakdown"]["fallback_cover_art_url"] = loser_breakdown[
                "fallback_cover_art_url"
            ]
        by_mbid[mbid] = merged

    merged_list = list(by_mbid.values()) + without_mbid
    merged_list.sort(key=lambda c: c["score"], reverse=True)
    return merged_list


def _fallback_catalog_cover_url(cand: Optional[dict[str, Any]]) -> Optional[str]:
    if not cand:
        return None
    breakdown = cand.get("score_breakdown") or {}
    return breakdown.get("fallback_cover_art_url") or None


def build_provenance(
    match_source: str,
    fields: dict[str, Any],
    *,
    extra_providers: Optional[list[str]] = None,
    gemini_model: Optional[str] = None,
) -> dict[str, Any]:
    """Assemble per-field provenance JSON for the final metadata written to a track."""
    normalized_fields: dict[str, Any] = {
        "title": fields.get("title") or None,
        "artist": fields.get("artist") or None,
        "album": fields.get("album") or None,
        "year": fields.get("year") or None,
        "genres": list(fields.get("genres") or []),
        "cover": fields.get("cover") or None,
    }
    providers: list[str] = []
    for src in (
        [match_source]
        + list(extra_providers or [])
        + [
            normalized_fields["title"],
            normalized_fields["artist"],
            normalized_fields["album"],
            normalized_fields["year"],
            *normalized_fields["genres"],
            normalized_fields["cover"],
        ]
    ):
        if src and src not in providers:
            providers.append(src)
    prov: dict[str, Any] = {
        "match": match_source,
        "providers": providers,
        "fields": normalized_fields,
    }
    if gemini_model and "gemini" in providers:
        prov["gemini_model"] = gemini_model
    return prov


def merge_genre_sources(
    *genre_source_pairs: tuple[list[str], str | list[str]]
) -> tuple[list[str], list[str]]:
    """Merge genre lists in order while recording each source that contributed new genres."""
    merged: list[str] = []
    seen_genres: set[str] = set()
    sources: list[str] = []

    for genre_list, raw_src in genre_source_pairs:
        added_any = False
        for g in normalize_genres(genre_list):
            key = g.casefold()
            if key not in seen_genres:
                seen_genres.add(key)
                merged.append(g)
                added_any = True
        if added_any and raw_src:
            src_list = raw_src if isinstance(raw_src, list) else [raw_src]
            for s in src_list:
                if s and s not in sources:
                    sources.append(s)

    return merged, sources


def youtube_thumbnail_candidates(youtube_id: Optional[str]) -> list[str]:
    """Return ordered fallback YouTube thumbnail URLs for a video ID."""
    vid = (youtube_id or "").strip()
    if not vid:
        return []
    encoded = urllib.parse.quote(vid, safe="")
    return [f"https://i.ytimg.com/vi/{encoded}/{variant}" for variant in YT_THUMBNAIL_VARIANTS]


def _download_cover_art_details(
    cover_art_url: Optional[str],
    fallback_thumb_url: Optional[str],
    *,
    fallback_catalog_cover_url: Optional[str] = None,
    youtube_id: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> tuple[Optional[bytes], Optional[str], Optional[str]]:
    """Fetch cover art and return ``(image_bytes, source, resolved_url)``."""
    candidates: list[tuple[str, str]] = []
    seen_urls: set[str] = set()

    def _add(url: Optional[str], source: str) -> None:
        if url and url not in seen_urls:
            seen_urls.add(url)
            candidates.append((url, source))

    _add(cover_art_url, "musicbrainz")
    _add(fallback_catalog_cover_url, "musicbrainz")
    _add(fallback_thumb_url, "youtube")
    for yt_url in youtube_thumbnail_candidates(youtube_id):
        _add(yt_url, "youtube")

    if not candidates:
        return None, None, None

    sess = session or requests.Session()
    headers = {"User-Agent": MB_USER_AGENT}
    for url, source in candidates:
        try:
            resp = sess.get(url, headers=headers, timeout=12)
            if resp.status_code == 200 and resp.content:
                cropped = crop_thumbnail_square(resp.content)
                if cropped:
                    return cropped, source, url
        except Exception as exc:
            logger.debug("Cover art fetch failed for %s: %s", url, exc)
    return None, None, None


def download_cover_art_with_source(
    cover_art_url: Optional[str],
    fallback_thumb_url: Optional[str],
    *,
    fallback_catalog_cover_url: Optional[str] = None,
    youtube_id: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> tuple[Optional[bytes], Optional[str]]:
    """Fetch cover art and return ``(image_bytes, source)``."""
    img, source, _url = _download_cover_art_details(
        cover_art_url,
        fallback_thumb_url,
        fallback_catalog_cover_url=fallback_catalog_cover_url,
        youtube_id=youtube_id,
        session=session,
    )
    return img, source


def download_cover_art(
    cover_art_url: Optional[str],
    fallback_thumb_url: Optional[str],
    *,
    fallback_catalog_cover_url: Optional[str] = None,
    youtube_id: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> Optional[bytes]:
    """Fetch release cover art, then release-group cover art, else square-cropped YouTube thumb."""
    img, _ = download_cover_art_with_source(
        cover_art_url,
        fallback_thumb_url,
        fallback_catalog_cover_url=fallback_catalog_cover_url,
        youtube_id=youtube_id,
        session=session,
    )
    return img


def _resolve_cover_art_details(
    mp3_info: dict[str, Any],
    catalog_cover_url: Optional[str],
    yt_thumbnail_url: Optional[str],
    *,
    fallback_catalog_cover_url: Optional[str] = None,
    youtube_id: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> tuple[Optional[bytes], Optional[str], Optional[str]]:
    """Shared cover-art precedence rule returning ``(image_bytes, cover_source, resolved_url)``."""
    if mp3_info.get("has_art"):
        return None, "existing_tags", None
    return _download_cover_art_details(
        catalog_cover_url,
        yt_thumbnail_url,
        fallback_catalog_cover_url=fallback_catalog_cover_url,
        youtube_id=youtube_id,
        session=session,
    )


def resolve_cover_art_with_source(
    mp3_info: dict[str, Any],
    catalog_cover_url: Optional[str],
    yt_thumbnail_url: Optional[str],
    *,
    fallback_catalog_cover_url: Optional[str] = None,
    youtube_id: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> tuple[Optional[bytes], Optional[str]]:
    """Shared cover-art precedence rule returning ``(image_bytes, cover_source)``."""
    img, source, _url = _resolve_cover_art_details(
        mp3_info,
        catalog_cover_url,
        yt_thumbnail_url,
        fallback_catalog_cover_url=fallback_catalog_cover_url,
        youtube_id=youtube_id,
        session=session,
    )
    return img, source


def resolve_cover_art(
    mp3_info: dict[str, Any],
    catalog_cover_url: Optional[str],
    yt_thumbnail_url: Optional[str],
    *,
    fallback_catalog_cover_url: Optional[str] = None,
    youtube_id: Optional[str] = None,
    session: Optional[requests.Session] = None,
) -> Optional[bytes]:
    """Shared cover-art precedence rule, applied on every enrichment/review/fallback path.

    Priority: (1) existing embedded artwork is kept untouched; (2) otherwise the Cover Art
    Archive release cover; (3) otherwise the Cover Art Archive release-group cover;
    (4) otherwise the cropped square YouTube thumbnail (stored URL or ``i.ytimg.com``
    fallback from ``youtube_id``). Returns None when nothing should be written
    (including when existing art should be left alone).
    """
    img, _ = resolve_cover_art_with_source(
        mp3_info,
        catalog_cover_url,
        yt_thumbnail_url,
        fallback_catalog_cover_url=fallback_catalog_cover_url,
        youtube_id=youtube_id,
        session=session,
    )
    return img


def format_candidate_source(
    provider: str, breakdown: Optional[dict[str, Any]] = None
) -> str:
    """Return a concise provider label (e.g. 'acoustid+musicbrainz', 'acoustid+gemini')."""
    bd = breakdown or {}
    if provider == "acoustid":
        if bd.get("gemini_enriched"):
            return "acoustid+gemini"
        if bd.get("mb_enriched") or "musicbrainz" in (bd.get("merged_providers") or []):
            return "acoustid+musicbrainz"
    elif provider == "musicbrainz" and "acoustid" in (bd.get("merged_providers") or []):
        return "acoustid+musicbrainz"
    return provider


def _summarize_error_reasons(errors: list[str]) -> list[str]:
    """Convert verbose provider error strings into compact, scannable tokens."""
    tokens: list[str] = []
    for err in errors:
        low = err.lower()
        if low.startswith("offline mode"):
            tok = "offline"
        elif "acoustid skipped" in low and "circuit breaker" in low:
            tok = "acoustid:breaker"
        elif low.startswith("acoustid:"):
            tok = "acoustid:error"
        elif "musicbrainz skipped" in low and "circuit breaker" in low:
            tok = "mb:breaker"
        elif low.startswith("musicbrainz:"):
            if "503" in low:
                tok = "mb:503"
            elif "429" in low:
                tok = "mb:429"
            else:
                tok = "mb:error"
        elif "gemini skipped" in low and "circuit breaker" in low:
            tok = "gemini:breaker"
        elif "gemini returned not_found" in low:
            tok = "gemini:not_found"
        elif "gemini returned no usable result" in low:
            tok = "gemini:empty"
        elif low.startswith("gemini:"):
            if "429" in low:
                tok = "gemini:429"
            elif "503" in low:
                tok = "gemini:503"
            else:
                tok = "gemini:error"
        else:
            tok = err[:40]
        if tok not in tokens:
            tokens.append(tok)
    return tokens


@dataclass
class _TrackContext:
    """Everything computed for one track after tiers 1-3, before Gemini/finalization."""

    track: dict[str, Any]
    mp3_path: Path
    mp3_info: dict[str, Any]
    duration_sec: Optional[float]
    parsed: ParsedMetadata
    fallback_title: str
    fallback_artist: str
    raw_album: Optional[str]
    raw_year: Optional[int]
    yt_genres: list[str]
    existing_genres: list[str]
    fallback_thumb: Optional[str]
    candidates: list[dict[str, Any]]
    best: Optional[dict[str, Any]]
    best_score: float
    auto_threshold: float
    review_threshold: float
    yt_title: Optional[str]
    yt_uploader: Optional[str]
    item_id: str
    alt_title: Optional[str] = None
    alt_artists: Optional[list[str]] = None
    provider_errors: list[str] = field(default_factory=list)
    fallback_title_source: str = "existing_tags"
    fallback_artist_source: Optional[str] = None
    raw_album_source: Optional[str] = None
    raw_year_source: Optional[str] = None
    offline: bool = False
    progress_track: Optional[dict[str, Any]] = None


def _raw_track_label(ctx: _TrackContext) -> str:
    return ctx.yt_title or ctx.track.get("title") or ctx.mp3_path.stem or f"#{ctx.track['id']}"


def _build_progress_track(
    ctx: _TrackContext,
    *,
    status: str,
    title: str,
    artist: Optional[str],
    album: Optional[str],
    genres: list[str],
    release_year: Optional[int],
    source: str,
    confidence: Optional[float],
    error: Optional[str],
    provenance: dict[str, Any],
    source_label: str,
    cover_source: Optional[str],
    proposed: Optional[dict[str, Any]] = None,
    reasons: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Build an updated track snapshot with rich enrichment telemetry for progress callbacks."""
    payload = dict(ctx.track)
    payload.update(
        {
            "title": title,
            "artist": artist,
            "album": album,
            "genres": genres,
            "release_year": release_year,
            "enrichment_status": status,
            "enrichment_confidence": confidence,
            "enrichment_error": error,
            "enrichment_source": source,
            "enrichment_provenance": provenance,
        }
    )
    prop_bd = (proposed or {}).get("score_breakdown") or {}
    prop_provider = (proposed or {}).get("provider")
    payload["_enrichment"] = {
        "raw_label": _raw_track_label(ctx),
        "source_label": source_label,
        "score": confidence,
        "cover_source": cover_source,
        "has_album": bool(album),
        "has_year": bool(release_year),
        "has_genres": bool(genres),
        "proposed_title": (proposed or {}).get("candidate_title"),
        "proposed_artist": (proposed or {}).get("candidate_artist"),
        "proposed_source": (
            format_candidate_source(prop_provider, prop_bd) if prop_provider else None
        ),
        "proposed_score": (proposed or {}).get("score"),
        "reasons": list(reasons or []),
    }
    return payload


def prepare_enrichment_context(
    db: LibraryDB,
    track: dict[str, Any],
    *,
    yt_meta: Optional[dict[str, Any]] = None,
    fetch_yt_if_missing: bool = False,
    session: Optional[requests.Session] = None,
    mb_breaker: Optional[_CircuitBreaker] = None,
    acoustid_breaker: Optional[_CircuitBreaker] = None,
    offline: bool = False,
) -> Optional[_TrackContext]:
    """Run tiers 1-3 (source extraction/cleaning, AcoustID+MB lookup, MB text search) for one track.

    Returns None for tag-locked tracks or tracks with a missing/absent file (nothing to do).
    Raises AcoustIDSetupError if ``acoustid_api_key`` is configured online without ``fpcalc``
    or ``pyacoustid``. Records transient provider errors in ``ctx.provider_errors`` so callers
    can still apply safe fallback tags immediately while marking the track ``fallback_retry``.
    """
    if track.get("tags_locked"):
        return None
    rel_path = track.get("file_path")
    if not rel_path:
        return None
    mp3_path = db.library_path / rel_path
    if not mp3_path.exists():
        return None

    mp3_info = read_mp3_info(mp3_path)
    duration_sec = track.get("duration_sec") or mp3_info.get("duration_sec")

    # Tier 1: Extract source metadata (YouTube JSON / DB / ID3 / filename) and clean strings
    if (
        yt_meta is None
        and fetch_yt_if_missing
        and not track.get("raw_yt_title")
        and track.get("youtube_id")
    ):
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
    if (yt_meta or {}).get("track") or (yt_meta or {}).get("title") or track.get("raw_yt_title"):
        fallback_title_source = "youtube"
    elif mp3_info.get("title"):
        fallback_title_source = "existing_tags"
    elif track.get("source") == "youtube":
        fallback_title_source = "youtube"
    else:
        fallback_title_source = "existing_tags"

    raw_artist = (yt_meta or {}).get("artist") or mp3_info.get("artist")
    raw_album = (yt_meta or {}).get("album") or mp3_info.get("album")
    raw_album_source = (
        "youtube"
        if (yt_meta or {}).get("album")
        else ("existing_tags" if mp3_info.get("album") else None)
    )
    raw_year = (yt_meta or {}).get("release_year") or mp3_info.get("release_year")
    raw_year_source = (
        "youtube"
        if (yt_meta or {}).get("release_year")
        else ("existing_tags" if mp3_info.get("release_year") else None)
    )
    yt_genres = normalize_genres((yt_meta or {}).get("genres"))
    existing_genres = normalize_genres(track.get("genres") or mp3_info.get("genres"))
    fallback_thumb = (yt_meta or {}).get("thumbnail") or track.get("raw_yt_thumbnail")
    if duration_sec is None and yt_meta:
        duration_sec = yt_meta.get("duration")

    parsed = clean_artist_and_title(raw_title, known_artist=raw_artist)
    fallback_title = parsed.title
    fallback_artist = format_artist_tag(parsed.artists)
    if not fallback_artist:
        fallback_artist_source = None
    elif (yt_meta or {}).get("artist"):
        fallback_artist_source = "youtube"
    elif mp3_info.get("artist"):
        fallback_artist_source = "existing_tags"
    else:
        fallback_artist_source = fallback_title_source
    alt = alternate_interpretation(raw_title, raw_artist)
    logger.debug(
        "Track #%s (%s) Tier 1 cleaned: title=%r artists=%r album=%r year=%s dur=%s",
        track["id"],
        mp3_path.name,
        fallback_title,
        parsed.artists,
        raw_album,
        raw_year,
        f"{duration_sec:.1f}s" if duration_sec is not None else "?",
    )

    auto_threshold = db.get_float_setting("confidence_auto", 0.88)
    review_threshold = db.get_float_setting("confidence_review", 0.60)
    dur_tol = db.get_float_setting("duration_tolerance_sec", DEFAULT_DURATION_TOLERANCE_SEC)
    acoustid_key = (db.get_setting("acoustid_api_key", "") or "").strip()
    raw_mb_attempts = db.get_setting("musicbrainz_attempts")
    mb_attempts = int(raw_mb_attempts) if raw_mb_attempts is not None else DEFAULT_MUSICBRAINZ_ATTEMPTS

    candidates: list[dict[str, Any]] = []
    provider_errors: list[str] = []

    if offline:
        provider_errors.append("Offline mode: online lookups skipped")
    else:
        # Tier 2: AcoustID audio fingerprint lookup + MusicBrainz recording enrichment
        if acoustid_key:
            validate_acoustid_setup(acoustid_key)
            if acoustid_breaker is not None and acoustid_breaker.is_open:
                reason = acoustid_breaker.last_error or "circuit breaker open"
                provider_errors.append(f"AcoustID skipped (circuit breaker open: {reason})")
            else:
                fp_cands: list[dict[str, Any]] = []
                try:
                    fp_cands = lookup_acoustid(mp3_path, acoustid_key, duration_sec=duration_sec)
                    if acoustid_breaker is not None:
                        acoustid_breaker.record_success()
                except AcoustIDSetupError:
                    raise
                except Exception as exc:
                    msg = str(exc)
                    logger.warning(
                        "AcoustID lookup failed for track #%s ('%s'): %s; continuing to next tier",
                        track["id"],
                        parsed.title,
                        msg,
                    )
                    provider_errors.append(f"AcoustID: {msg}")
                    if acoustid_breaker is not None and acoustid_breaker.record_failure(msg):
                        logger.warning(
                            "AcoustID circuit breaker opened after %d consecutive failures; "
                            "skipping AcoustID for remaining tracks in this run",
                            acoustid_breaker.threshold,
                        )
                if fp_cands:
                    candidates = _enrich_acoustid_candidates_with_mb(
                        fp_cands,
                        auto_threshold=auto_threshold,
                        review_threshold=review_threshold,
                        mb_attempts=mb_attempts,
                        session=session,
                        mb_breaker=mb_breaker,
                        provider_errors=provider_errors,
                        track_id=track["id"],
                    )

        # Tier 3: MusicBrainz text search when Tier 2 did not reach auto_threshold
        if not candidates or candidates[0]["score"] < auto_threshold:
            if mb_breaker is not None and mb_breaker.is_open:
                reason = mb_breaker.last_error or "circuit breaker open"
                provider_errors.append(f"MusicBrainz skipped (circuit breaker open: {reason})")
            else:
                try:
                    mb_cands = search_musicbrainz(
                        parsed.title,
                        parsed.artists,
                        duration_sec,
                        duration_tolerance=dur_tol,
                        max_attempts=mb_attempts,
                        session=session,
                    )
                    if mb_breaker is not None:
                        mb_breaker.record_success()
                    if mb_cands:
                        candidates = _merge_candidates(candidates, mb_cands)
                except Exception as exc:
                    msg = str(exc)
                    logger.warning(
                        "MusicBrainz lookup failed for track #%s ('%s'): %s; continuing to next tier",
                        track["id"],
                        parsed.title,
                        msg,
                    )
                    provider_errors.append(f"MusicBrainz: {msg}")
                    if mb_breaker is not None and mb_breaker.record_failure(msg):
                        logger.warning(
                            "MusicBrainz circuit breaker opened after %d consecutive failures; "
                            "skipping MusicBrainz for remaining tracks in this run",
                            mb_breaker.threshold,
                        )

    best = candidates[0] if candidates else None
    best_score = best["score"] if best else 0.0
    if best is not None:
        logger.debug(
            "Track #%s top catalog candidate: source=%s score=%.4f title=%r artist=%r breakdown=%s",
            track["id"],
            format_candidate_source(best["provider"], best.get("score_breakdown")),
            best_score,
            best.get("candidate_title"),
            best.get("candidate_artist"),
            best.get("score_breakdown"),
        )
    elif not offline:
        logger.debug(
            "Track #%s had no catalog candidates (errors=%s)",
            track["id"],
            provider_errors or "none",
        )

    return _TrackContext(
        track=track,
        mp3_path=mp3_path,
        mp3_info=mp3_info,
        duration_sec=duration_sec,
        parsed=parsed,
        fallback_title=fallback_title,
        fallback_artist=fallback_artist,
        raw_album=raw_album,
        raw_year=raw_year,
        yt_genres=yt_genres,
        existing_genres=existing_genres,
        fallback_thumb=fallback_thumb,
        candidates=candidates,
        best=best,
        best_score=best_score,
        auto_threshold=auto_threshold,
        review_threshold=review_threshold,
        yt_title=(yt_meta or {}).get("title") or track.get("raw_yt_title"),
        yt_uploader=(yt_meta or {}).get("uploader") or track.get("raw_yt_uploader"),
        item_id=str(track["id"]),
        alt_title=alt.title if alt else None,
        alt_artists=alt.artists if alt else None,
        provider_errors=provider_errors,
        fallback_title_source=fallback_title_source,
        fallback_artist_source=fallback_artist_source,
        raw_album_source=raw_album_source,
        raw_year_source=raw_year_source,
        offline=offline,
    )


def _finalize_auto(db: LibraryDB, ctx: _TrackContext, *, session: Optional[requests.Session] = None) -> str:
    """Tier 4: write a high-confidence MusicBrainz/AcoustID match directly to ID3 + SQLite."""
    best = ctx.best
    assert best is not None
    breakdown = best.get("score_breakdown") or {}
    fs = breakdown.get("field_sources") or {}
    provider = best["provider"]

    cand_title = sanitize_metadata_text(best["candidate_title"] or "")
    final_title = cand_title or sanitize_metadata_text(ctx.fallback_title)
    title_source = (fs.get("title") or provider) if cand_title else (ctx.fallback_title_source if final_title else None)

    cand_artist = sanitize_metadata_text(best.get("candidate_artist") or "")
    final_artist = cand_artist or sanitize_metadata_text(ctx.fallback_artist)
    artist_source = (fs.get("artist") or provider) if cand_artist else (ctx.fallback_artist_source if final_artist else None)

    cand_album = sanitize_metadata_text(best.get("candidate_album") or "")
    final_album = cand_album or sanitize_metadata_text(ctx.raw_album or "")
    album_source = (fs.get("album") or provider) if cand_album else (ctx.raw_album_source if final_album else None)

    cand_genres = normalize_genres(best.get("candidate_genres"))
    final_genres, genre_sources = merge_genre_sources(
        (ctx.yt_genres, "youtube"),
        (cand_genres, fs.get("genres") or provider),
        (ctx.existing_genres, "existing_tags"),
    )

    cand_year = best.get("candidate_year")
    final_year = cand_year or ctx.raw_year
    year_source = (fs.get("year") or provider) if cand_year else (ctx.raw_year_source if final_year else None)

    cover_bytes, cover_source, resolved_cover_url = _resolve_cover_art_details(
        ctx.mp3_info,
        best.get("cover_art_url"),
        ctx.fallback_thumb,
        fallback_catalog_cover_url=_fallback_catalog_cover_url(best),
        youtube_id=ctx.track.get("youtube_id"),
        session=session,
    )
    saved_yt_thumb = ctx.fallback_thumb or (
        resolved_cover_url if cover_source == "youtube" else None
    )

    gemini_model = breakdown.get("gemini_model") or (
        breakdown.get("model") if provider == "gemini" else None
    )
    provenance = build_provenance(
        provider,
        {
            "title": title_source,
            "artist": artist_source,
            "album": album_source,
            "year": year_source,
            "genres": genre_sources,
            "cover": cover_source,
        },
        extra_providers=breakdown.get("merged_providers"),
        gemini_model=gemini_model,
    )

    write_mp3_tags(
        ctx.mp3_path,
        title=final_title,
        artist=final_artist,
        album=final_album,
        genres=final_genres,
        release_year=final_year,
        cover_bytes=cover_bytes,
        youtube_id=ctx.track.get("youtube_id"),
        source=ctx.track.get("source"),
        clear_blank_standard=True,
    )
    with db.transaction():
        db.replace_pending_candidates(ctx.track["id"], [])
        db.update_track(
            ctx.track["id"],
            title=final_title,
            artist=final_artist or None,
            album=final_album or None,
            genres=final_genres,
            release_year=final_year,
            duration_sec=ctx.duration_sec,
            raw_yt_title=ctx.yt_title,
            raw_yt_uploader=ctx.yt_uploader,
            raw_yt_thumbnail=saved_yt_thumb,
            enrichment_status="auto_tagged",
            enrichment_confidence=ctx.best_score,
            enrichment_error=None,
            enrichment_source=provider,
            enrichment_provenance=provenance,
        )
    source_label = format_candidate_source(provider, breakdown)
    logger.info(
        "Track #%s auto_tagged via %s (score=%.4f): %s — %s [album=%r, year=%s, genres=%d, cover=%s]",
        ctx.track["id"],
        source_label,
        ctx.best_score,
        final_artist or "(none)",
        final_title,
        final_album or None,
        final_year,
        len(final_genres),
        cover_source or "none",
    )
    logger.debug("Track #%s provenance: %s", ctx.track["id"], provenance)
    ctx.progress_track = _build_progress_track(
        ctx,
        status="auto_tagged",
        title=final_title,
        artist=final_artist or None,
        album=final_album or None,
        genres=final_genres,
        release_year=final_year,
        source=provider,
        confidence=ctx.best_score,
        error=None,
        provenance=provenance,
        source_label=source_label,
        cover_source=cover_source,
    )
    return "auto_tagged"


def _apply_fallback_tags(
    ctx: _TrackContext, *, session: Optional[requests.Session] = None
) -> tuple[list[str], str, dict[str, Any], Optional[str]]:
    """Write conservative safe-fallback ID3 tags without wiping existing populated fields."""
    if ctx.offline:
        cover_bytes = None
        cover_source = "existing_tags" if ctx.mp3_info.get("has_art") else None
        resolved_cover_url = None
    else:
        cover_bytes, cover_source, resolved_cover_url = _resolve_cover_art_details(
            ctx.mp3_info,
            None,
            ctx.fallback_thumb,
            youtube_id=ctx.track.get("youtube_id"),
            session=session,
        )
    saved_yt_thumb = ctx.fallback_thumb or (
        resolved_cover_url if cover_source == "youtube" else None
    )
    fallback_genres, genre_sources = merge_genre_sources(
        (ctx.yt_genres, "youtube"),
        (ctx.existing_genres, "existing_tags"),
    )
    write_mp3_tags(
        ctx.mp3_path,
        title=ctx.fallback_title,
        artist=ctx.fallback_artist,
        album=ctx.raw_album or "",
        genres=fallback_genres,
        release_year=ctx.raw_year,
        cover_bytes=cover_bytes,
        youtube_id=ctx.track.get("youtube_id"),
        source=ctx.track.get("source"),
        clear_blank_standard=False,
    )
    saved_artist = ctx.fallback_artist or ctx.mp3_info.get("artist") or ctx.track.get("artist") or None
    artist_source = (
        ctx.fallback_artist_source
        if ctx.fallback_artist
        else ("existing_tags" if saved_artist else None)
    )
    match_source = (
        "youtube"
        if (ctx.track.get("source") == "youtube" or ctx.fallback_title_source == "youtube")
        else "existing_tags"
    )
    provenance = build_provenance(
        match_source,
        {
            "title": ctx.fallback_title_source if ctx.fallback_title else None,
            "artist": artist_source,
            "album": ctx.raw_album_source if ctx.raw_album else None,
            "year": ctx.raw_year_source if ctx.raw_year else None,
            "genres": genre_sources,
            "cover": cover_source,
        },
    )
    return fallback_genres, match_source, provenance, saved_yt_thumb


def _finalize_review(
    db: LibraryDB,
    ctx: _TrackContext,
    candidates_for_review: list[dict[str, Any]],
    *,
    confidence: Optional[float],
    session: Optional[requests.Session] = None,
) -> str:
    fallback_genres, match_source, provenance, saved_yt_thumb = _apply_fallback_tags(
        ctx, session=session
    )
    saved_artist = ctx.fallback_artist or ctx.mp3_info.get("artist") or ctx.track.get("artist") or None
    with db.transaction():
        db.replace_pending_candidates(ctx.track["id"], candidates_for_review)
        db.update_track(
            ctx.track["id"],
            title=ctx.fallback_title,
            artist=saved_artist,
            album=ctx.raw_album or None,
            genres=fallback_genres,
            release_year=ctx.raw_year,
            duration_sec=ctx.duration_sec,
            raw_yt_title=ctx.yt_title,
            raw_yt_uploader=ctx.yt_uploader,
            raw_yt_thumbnail=saved_yt_thumb,
            enrichment_status="pending_review",
            enrichment_confidence=confidence,
            enrichment_error=None,
            enrichment_source=match_source,
            enrichment_provenance=provenance,
        )
    top = candidates_for_review[0] if candidates_for_review else None
    top_source = (
        format_candidate_source(top["provider"], top.get("score_breakdown"))
        if top
        else match_source
    )
    cover_source = (provenance.get("fields") or {}).get("cover")
    logger.info(
        "Track #%s pending_review (%d candidate(s), top=%s score=%.2f -> %s — %s); "
        "fallback written: %s — %s [cover=%s]",
        ctx.track["id"],
        len(candidates_for_review),
        top_source,
        confidence or 0.0,
        (top or {}).get("candidate_artist") or "(none)",
        (top or {}).get("candidate_title") or "?",
        saved_artist or "(none)",
        ctx.fallback_title,
        cover_source or "none",
    )
    logger.debug("Track #%s provenance: %s", ctx.track["id"], provenance)
    ctx.progress_track = _build_progress_track(
        ctx,
        status="pending_review",
        title=ctx.fallback_title,
        artist=saved_artist,
        album=ctx.raw_album or None,
        genres=fallback_genres,
        release_year=ctx.raw_year,
        source=match_source,
        confidence=confidence,
        error=None,
        provenance=provenance,
        source_label=top_source,
        cover_source=cover_source,
        proposed=top,
    )
    return "pending_review"


def _finalize_fallback_only(
    db: LibraryDB,
    ctx: _TrackContext,
    *,
    retryable_error: Optional[str] = None,
    reasons: Optional[list[str]] = None,
    session: Optional[requests.Session] = None,
) -> str:
    fallback_genres, match_source, provenance, saved_yt_thumb = _apply_fallback_tags(
        ctx, session=session
    )
    saved_artist = ctx.fallback_artist or ctx.mp3_info.get("artist") or ctx.track.get("artist") or None
    status = "fallback_retry" if retryable_error else "fallback_only"
    with db.transaction():
        db.replace_pending_candidates(ctx.track["id"], [])
        db.update_track(
            ctx.track["id"],
            title=ctx.fallback_title,
            artist=saved_artist,
            album=ctx.raw_album or None,
            genres=fallback_genres,
            release_year=ctx.raw_year,
            duration_sec=ctx.duration_sec,
            raw_yt_title=ctx.yt_title,
            raw_yt_uploader=ctx.yt_uploader,
            raw_yt_thumbnail=saved_yt_thumb,
            enrichment_status=status,
            enrichment_confidence=ctx.best_score if ctx.best else None,
            enrichment_error=retryable_error,
            enrichment_source=match_source,
            enrichment_provenance=provenance,
        )
    reason_list = list(reasons or [])
    if not reason_list:
        reason_list = (
            _summarize_error_reasons([retryable_error]) if retryable_error else ["no_match"]
        )
    cover_source = (provenance.get("fields") or {}).get("cover")
    logger.info(
        "Track #%s %s (source=%s, reasons=%s): %s — %s [cover=%s]",
        ctx.track["id"],
        status,
        match_source,
        ",".join(reason_list),
        saved_artist or "(none)",
        ctx.fallback_title,
        cover_source or "none",
    )
    logger.debug("Track #%s provenance: %s", ctx.track["id"], provenance)
    ctx.progress_track = _build_progress_track(
        ctx,
        status=status,
        title=ctx.fallback_title,
        artist=saved_artist,
        album=ctx.raw_album or None,
        genres=fallback_genres,
        release_year=ctx.raw_year,
        source=match_source,
        confidence=ctx.best_score if ctx.best else None,
        error=retryable_error,
        provenance=provenance,
        source_label=match_source,
        cover_source=cover_source,
        reasons=reason_list,
    )
    return status


def _is_unenriched_acoustid_best(ctx: _TrackContext) -> bool:
    """Return True when the top candidate is an AcoustID hit whose MusicBrainz lookup failed."""
    best = ctx.best
    return bool(
        best is not None
        and best.get("provider") == "acoustid"
        and (best.get("score_breakdown") or {}).get("mb_enriched") is False
        and best.get("candidate_title")
    )


def _apply_gemini_metadata_to_acoustid_candidate(
    cand: dict[str, Any],
    gem_result: GeminiMatchResult,
    model: str,
    *,
    existing_album: Optional[str] = None,
    existing_year: Optional[int] = None,
    existing_genres: Optional[list[str]] = None,
) -> None:
    """Backfill missing album, genres, and year from Gemini while keeping AcoustID's title/artist."""
    breakdown = dict(cand.get("score_breakdown") or {})
    fs = dict(breakdown.get("field_sources") or {})
    if not cand.get("candidate_album") and not existing_album and gem_result.album:
        cand["candidate_album"] = sanitize_metadata_text(gem_result.album)
        fs["album"] = "gemini"
    if gem_result.genres:
        existing_keys = {
            g.casefold()
            for g in (list(cand.get("candidate_genres") or []) + list(existing_genres or []))
        }
        new_genres = [
            g for g in normalize_genres(gem_result.genres) if g.casefold() not in existing_keys
        ]
        if new_genres:
            cand["candidate_genres"] = normalize_genres(
                list(cand.get("candidate_genres") or []) + new_genres
            )
            prev_g_srcs = list(fs.get("genres") or [])
            if "gemini" not in prev_g_srcs:
                prev_g_srcs.append("gemini")
            fs["genres"] = prev_g_srcs
    if not cand.get("candidate_year") and not existing_year and gem_result.release_year:
        cand["candidate_year"] = gem_result.release_year
        fs["year"] = "gemini"
    breakdown["field_sources"] = fs
    breakdown["gemini_enriched"] = True
    breakdown["gemini_model"] = model
    cand["score_breakdown"] = breakdown


def _gemini_candidate_from_result(
    gem_result: GeminiMatchResult, model: str
) -> dict[str, Any]:
    cand_artist = format_artist_tag(gem_result.artists)
    cand_genres = normalize_genres(gem_result.genres)
    fs: dict[str, Any] = {}
    if gem_result.title:
        fs["title"] = "gemini"
    if cand_artist:
        fs["artist"] = "gemini"
    if gem_result.album:
        fs["album"] = "gemini"
    if gem_result.release_year:
        fs["year"] = "gemini"
    if cand_genres:
        fs["genres"] = ["gemini"]
    return {
        "provider": "gemini",
        "mb_recording_id": None,
        "mb_release_id": None,
        "candidate_title": gem_result.title,
        "candidate_artist": cand_artist,
        "candidate_album": gem_result.album,
        "candidate_genres": cand_genres,
        "candidate_year": gem_result.release_year,
        "candidate_duration_sec": None,
        "cover_art_url": None,
        "score": gem_result.confidence if gem_result.confidence is not None else 0.0,
        "score_breakdown": {"model": model, "self_reported": True, "field_sources": fs},
    }


def _finalize_resolution(
    db: LibraryDB,
    ctx: _TrackContext,
    gem_result: Optional[GeminiMatchResult],
    model: str,
    *,
    gemini_error: Optional[str] = None,
    session: Optional[requests.Session] = None,
    force_review: bool = False,
) -> str:
    """Resolve tier 4 for a below-auto-threshold track once any Gemini result is known.

    When the top candidate is an AcoustID hit whose MusicBrainz lookup failed and it meets
    ``review_threshold``, keep AcoustID's title/artist and backfill only missing album,
    genres, and year from Gemini. Otherwise, every valid Gemini match goes to review ordered
    first (its score is self-reported/unverified and never compared with catalog scores).
    When Gemini says not_found (or is disabled), fall back to any reviewable catalog
    candidate, else write safe fallback tags — marked ``fallback_retry`` if any enabled
    provider errored, or ``fallback_only`` if all enabled providers returned a clean miss.
    When *force_review* is True, even below-threshold and no-match tracks are sent to
    ``pending_review``.
    """
    if gem_result is not None and gem_result.match_status == "match":
        if _is_unenriched_acoustid_best(ctx) and ctx.best_score >= ctx.review_threshold:
            assert ctx.best is not None
            _apply_gemini_metadata_to_acoustid_candidate(
                ctx.best,
                gem_result,
                model,
                existing_album=ctx.raw_album,
                existing_year=ctx.raw_year,
                existing_genres=ctx.yt_genres + ctx.existing_genres,
            )
            others = [c for c in ctx.candidates if c is not ctx.best]
            candidates_for_review = [ctx.best] + others[:2]
            return _finalize_review(
                db, ctx, candidates_for_review, confidence=ctx.best_score, session=session
            )
        gemini_candidate = _gemini_candidate_from_result(gem_result, model)
        candidates_for_review = [gemini_candidate] + ctx.candidates[:3]
        return _finalize_review(
            db, ctx, candidates_for_review, confidence=gemini_candidate["score"], session=session
        )

    if (ctx.best is not None and ctx.best_score >= ctx.review_threshold) or force_review:
        return _finalize_review(
            db,
            ctx,
            ctx.candidates[:3],
            confidence=ctx.best_score if ctx.best else None,
            session=session,
        )

    errors = list(ctx.provider_errors)
    if gemini_error:
        errors.append(gemini_error)
    retryable_error = "; ".join(errors)[:500] if errors else None
    reasons = _summarize_error_reasons(errors) if errors else ["no_match"]
    return _finalize_fallback_only(
        db, ctx, retryable_error=retryable_error, reasons=reasons, session=session
    )


def _build_gemini_input(ctx: _TrackContext) -> GeminiTrackInput:
    if _is_unenriched_acoustid_best(ctx):
        assert ctx.best is not None
        ac_title = sanitize_metadata_text(ctx.best["candidate_title"])
        ac_artist = sanitize_metadata_text(ctx.best.get("candidate_artist") or "")
        ac_artists = [ac_artist] if ac_artist else ctx.parsed.artists
        return GeminiTrackInput(
            item_id=ctx.item_id,
            filename_basename=ctx.mp3_path.name,
            cleaned_title=ac_title,
            artist_candidates=ac_artists,
            existing_title=ac_title,
            existing_artist=ac_artist or ctx.track.get("artist"),
            existing_album=ctx.raw_album or ctx.track.get("album"),
            existing_genres=ctx.existing_genres,
            alt_title=ctx.fallback_title if ctx.fallback_title != ac_title else ctx.alt_title,
            alt_artists=ctx.parsed.artists if ac_artists != ctx.parsed.artists else ctx.alt_artists,
        )
    return GeminiTrackInput(
        item_id=ctx.item_id,
        filename_basename=ctx.mp3_path.name,
        cleaned_title=ctx.fallback_title,
        artist_candidates=ctx.parsed.artists,
        existing_title=ctx.track.get("title"),
        existing_artist=ctx.track.get("artist"),
        existing_album=ctx.track.get("album"),
        existing_genres=ctx.existing_genres,
        alt_title=ctx.alt_title,
        alt_artists=ctx.alt_artists,
    )


def _gemini_settings(db: LibraryDB, use_gemini: bool) -> tuple[bool, str, str]:
    api_key = db.get_setting("gemini_api_key", "") or ""
    enabled = use_gemini and bool(api_key)
    model = db.get_setting("gemini_model", DEFAULT_GEMINI_MODEL) or DEFAULT_GEMINI_MODEL
    return enabled, api_key, model


def enrich_track(
    db: LibraryDB,
    track: dict[str, Any],
    *,
    yt_meta: Optional[dict[str, Any]] = None,
    fetch_yt_if_missing: bool = False,
    session: Optional[requests.Session] = None,
    use_gemini: bool = True,
    gemini_session: Optional[requests.Session] = None,
    offline: bool = False,
    force_review: bool = False,
) -> str:
    """Run the tiered metadata enrichment pipeline for one track.

    Returns the resulting enrichment status:
      'skipped_locked', 'auto_tagged', 'pending_review', 'fallback_only', or 'fallback_retry'.

    Transient provider errors still apply conservative fallback tags immediately while
    marking the track ``fallback_retry`` so future ``enrich`` runs retry it automatically.
    When *force_review* is True, every unlocked track is queued for ``pending_review``
    instead of being auto-tagged or marked fallback-only/retry.
    """
    ctx = prepare_enrichment_context(
        db,
        track,
        yt_meta=yt_meta,
        fetch_yt_if_missing=fetch_yt_if_missing,
        session=session,
        offline=offline,
    )
    if ctx is None:
        return "skipped_locked"

    is_auto = ctx.best_score >= ctx.auto_threshold
    needs_gemini_metadata = is_auto and _is_unenriched_acoustid_best(ctx)
    if is_auto and not needs_gemini_metadata:
        if force_review:
            return _finalize_review(
                db, ctx, ctx.candidates[:3], confidence=ctx.best_score, session=session
            )
        return _finalize_auto(db, ctx, session=session)

    gemini_enabled, api_key, model = _gemini_settings(db, use_gemini and not offline)
    if not gemini_enabled:
        if is_auto:
            if force_review:
                return _finalize_review(
                    db, ctx, ctx.candidates[:3], confidence=ctx.best_score, session=session
                )
            return _finalize_auto(db, ctx, session=session)
        return _finalize_resolution(
            db, ctx, None, model, session=session, force_review=force_review
        )

    gemini_input = _build_gemini_input(ctx)
    gem_result: Optional[GeminiMatchResult] = None
    gem_error: Optional[str] = None
    try:
        gem_results = query_gemini_batch(
            [gemini_input], api_key=api_key, model=model, session=gemini_session
        )
        gem_result = gem_results.get(ctx.item_id)
        if gem_result is None:
            gem_error = "Gemini returned no usable result"
            logger.warning(
                "Gemini returned no usable result for track #%s; continuing to next tier",
                track["id"],
            )
    except Exception as exc:
        gem_error = f"Gemini: {exc}"
        logger.warning(
            "Gemini lookup failed for track #%s: %s; continuing to next tier",
            track["id"],
            exc,
        )
    if is_auto:
        if gem_result is not None and gem_result.match_status == "match":
            assert ctx.best is not None
            _apply_gemini_metadata_to_acoustid_candidate(
                ctx.best,
                gem_result,
                model,
                existing_album=ctx.raw_album,
                existing_year=ctx.raw_year,
                existing_genres=ctx.yt_genres + ctx.existing_genres,
            )
        if force_review:
            return _finalize_review(
                db, ctx, ctx.candidates[:3], confidence=ctx.best_score, session=session
            )
        return _finalize_auto(db, ctx, session=session)
    return _finalize_resolution(
        db,
        ctx,
        gem_result,
        model,
        gemini_error=gem_error,
        session=session,
        force_review=force_review,
    )


def finalize_enrichment_contexts(
    db: LibraryDB,
    contexts: list[_TrackContext],
    *,
    use_gemini: bool = True,
    gemini_session: Optional[requests.Session] = None,
    gemini_chunk_size: int = DEFAULT_GEMINI_CHUNK_SIZE,
    gemini_breaker: Optional[_CircuitBreaker] = None,
    session: Optional[requests.Session] = None,
    offline: bool = False,
    force_review: bool = False,
    progress_cb: Optional[Callable[[_TrackContext, str], None]] = None,
    phase_cb: Optional[Callable[[str, dict[str, Any]], None]] = None,
) -> dict[int, str]:
    """Finalize already-prepared contexts, batching any Gemini calls for unresolved tracks.

    Contexts above the auto-confidence threshold are finalized immediately (no Gemini call
    needed). Remaining tracks are resolved together in Gemini request batches (respecting
    *gemini_breaker* when supplied). Tracks with no auto/review match still receive safe
    fallback tags immediately, marked ``fallback_retry`` if any enabled provider errored or
    ``fallback_only`` when all enabled providers returned a clean miss. When *force_review*
    is True, all contexts are finalized as ``pending_review`` instead.
    """
    statuses: dict[int, str] = {}
    gemini_enabled, api_key, model = _gemini_settings(db, use_gemini and not offline)
    needs_gemini_auto: list[_TrackContext] = []
    unresolved: list[_TrackContext] = []
    owned_session: Optional[requests.Session] = None
    active_session = session
    if active_session is None and not offline:
        owned_session = requests.Session()
        active_session = owned_session

    try:
        for ctx in contexts:
            if ctx.best_score >= ctx.auto_threshold:
                if gemini_enabled and _is_unenriched_acoustid_best(ctx):
                    needs_gemini_auto.append(ctx)
                else:
                    if force_review:
                        status = _finalize_review(
                            db,
                            ctx,
                            ctx.candidates[:3],
                            confidence=ctx.best_score,
                            session=active_session,
                        )
                    else:
                        status = _finalize_auto(db, ctx, session=active_session)
                    statuses[ctx.track["id"]] = status
                    if progress_cb:
                        progress_cb(ctx, status)
            else:
                unresolved.append(ctx)

        gemini_queue = needs_gemini_auto + unresolved
        if not gemini_queue:
            return statuses

        gemini_results: dict[str, GeminiMatchResult] = {}
        failed_item_ids: set[str] = set()
        batch_error_summary: Optional[str] = None

        if gemini_enabled:
            if gemini_breaker is not None and gemini_breaker.is_open:
                reason = gemini_breaker.last_error or "circuit breaker open"
                batch_error_summary = f"Gemini skipped (circuit breaker open: {reason})"
                failed_item_ids.update(ctx.item_id for ctx in gemini_queue)
            else:
                logger.info(
                    "Querying Gemini (%s) for %d track(s) (%d backfill, %d unresolved)",
                    model,
                    len(gemini_queue),
                    len(needs_gemini_auto),
                    len(unresolved),
                )
                if phase_cb:
                    phase_cb(
                        "gemini_start",
                        {
                            "count": len(gemini_queue),
                            "backfill_count": len(needs_gemini_auto),
                            "unresolved_count": len(unresolved),
                            "model": model,
                        },
                    )
                max_consec = gemini_breaker.threshold if gemini_breaker is not None else None
                outcome = resolve_batches(
                    [_build_gemini_input(ctx) for ctx in gemini_queue],
                    api_key=api_key,
                    model=model,
                    chunk_size=gemini_chunk_size,
                    session=gemini_session,
                    max_consecutive_errors=max_consec,
                )
                gemini_results = outcome.results
                failed_item_ids = outcome.failed_item_ids
                for msg in outcome.errors:
                    logger.error("Gemini batch enrichment error: %s", msg)
                if outcome.errors:
                    batch_error_summary = f"Gemini: {outcome.errors[-1]}"
                if outcome.circuit_open and gemini_breaker is not None:
                    gemini_breaker.trip(outcome.errors[-1] if outcome.errors else "Gemini batch failed")
                matches = sum(1 for r in gemini_results.values() if r.match_status == "match")
                not_found = len(gemini_results) - matches
                logger.info(
                    "Gemini batch finished: %d match(es), %d not_found, %d failed%s",
                    matches,
                    not_found,
                    len(failed_item_ids),
                    " (circuit breaker open)" if outcome.circuit_open else "",
                )
                if phase_cb:
                    phase_cb(
                        "gemini_done",
                        {
                            "count": len(gemini_queue),
                            "matches": matches,
                            "not_found": not_found,
                            "failed": len(failed_item_ids),
                            "circuit_open": outcome.circuit_open,
                        },
                    )

        for ctx in needs_gemini_auto:
            tid = ctx.track["id"]
            gem_result = gemini_results.get(ctx.item_id)
            if gem_result is not None and gem_result.match_status == "match":
                assert ctx.best is not None
                _apply_gemini_metadata_to_acoustid_candidate(
                    ctx.best,
                    gem_result,
                    model,
                    existing_album=ctx.raw_album,
                    existing_year=ctx.raw_year,
                    existing_genres=ctx.yt_genres + ctx.existing_genres,
                )
            elif gem_result is None:
                logger.warning(
                    "Gemini returned no usable metadata backfill for AcoustID track #%s; keeping AcoustID tags",
                    tid,
                )
            if force_review:
                status = _finalize_review(
                    db,
                    ctx,
                    ctx.candidates[:3],
                    confidence=ctx.best_score,
                    session=active_session,
                )
            else:
                status = _finalize_auto(db, ctx, session=active_session)
            statuses[tid] = status
            if progress_cb:
                progress_cb(ctx, status)

        for ctx in unresolved:
            tid = ctx.track["id"]
            gem_result = gemini_results.get(ctx.item_id) if gemini_enabled else None
            gem_error: Optional[str] = None
            if gemini_enabled:
                if gem_result is None:
                    if ctx.item_id in failed_item_ids and batch_error_summary:
                        gem_error = batch_error_summary
                    else:
                        gem_error = "Gemini returned no usable result"
                    logger.warning(
                        "Gemini returned no usable result for track #%s; continuing to next tier",
                        tid,
                    )
                elif gem_result.match_status != "match" and ctx.provider_errors:
                    gem_error = "Gemini returned not_found"
            status = _finalize_resolution(
                db,
                ctx,
                gem_result,
                model,
                gemini_error=gem_error,
                session=active_session,
                force_review=force_review,
            )
            statuses[tid] = status
            if progress_cb:
                progress_cb(ctx, status)
    finally:
        if owned_session is not None:
            owned_session.close()

    return statuses


def enrich_tracks_batch(
    db: LibraryDB,
    tracks: list[dict[str, Any]],
    *,
    yt_meta_map: Optional[dict[int, dict[str, Any]]] = None,
    fetch_yt_if_missing: bool = False,
    session: Optional[requests.Session] = None,
    use_gemini: bool = True,
    gemini_session: Optional[requests.Session] = None,
    gemini_chunk_size: int = DEFAULT_GEMINI_CHUNK_SIZE,
    offline: bool = False,
    force_review: bool = False,
    progress_cb: Optional[Callable[[dict[str, Any], str], None]] = None,
    phase_cb: Optional[Callable[[str, dict[str, Any]], None]] = None,
) -> dict[int, str]:
    """Run tiered enrichment in chunks, persisting each chunk immediately.

    Processes tracks in chunks of *gemini_chunk_size* so interrupting with Ctrl+C preserves
    all completed chunks. Maintains run-level circuit breakers for AcoustID, MusicBrainz, and
    Gemini so outages fail fast into safe ``fallback_retry`` tags instead of hammering failing
    APIs. Raises AcoustIDSetupError immediately if ``acoustid_api_key`` is configured online
    without ``fpcalc`` or ``pyacoustid``.
    Returns {track_id: status}, where status is one of 'skipped_locked', 'auto_tagged',
    'pending_review', 'fallback_only', 'fallback_retry', or 'error'.
    """
    yt_meta_map = yt_meta_map or {}
    statuses: dict[int, str] = {}
    track_by_id = {t["id"]: t for t in tracks}
    chunk_size = max(1, gemini_chunk_size)
    total_chunks = math.ceil(len(tracks) / chunk_size) if tracks else 0

    acoustid_key = (db.get_setting("acoustid_api_key", "") or "").strip()
    if not offline:
        validate_acoustid_setup(acoustid_key)

    gemini_enabled, _, gemini_model = _gemini_settings(db, use_gemini and not offline)
    acoustid_enabled = bool(acoustid_key) and not offline

    mb_breaker = _CircuitBreaker("MusicBrainz", MB_CIRCUIT_BREAKER_THRESHOLD)
    acoustid_breaker = _CircuitBreaker("AcoustID", ACOUSTID_CIRCUIT_BREAKER_THRESHOLD)
    gemini_breaker = _CircuitBreaker("Gemini", GEMINI_CIRCUIT_BREAKER_THRESHOLD)

    counts: dict[str, int] = {
        "auto_tagged": 0,
        "pending_review": 0,
        "fallback_only": 0,
        "fallback_retry": 0,
        "error": 0,
        "skipped_locked": 0,
    }
    source_counts: dict[str, int] = {}
    cover_counts: dict[str, int] = {}

    def _record_outcome(payload: dict[str, Any], status: str) -> None:
        counts[status] = counts.get(status, 0) + 1
        meta = payload.get("_enrichment") or {}
        src_label = meta.get("source_label")
        if src_label and status not in ("error", "skipped_locked"):
            source_counts[src_label] = source_counts.get(src_label, 0) + 1
        if status not in ("error", "skipped_locked"):
            cov = meta.get("cover_source") or "none"
            cover_counts[cov] = cover_counts.get(cov, 0) + 1

    def _cb(ctx: _TrackContext, status: str) -> None:
        payload = ctx.progress_track or track_by_id[ctx.track["id"]]
        _record_outcome(payload, status)
        if progress_cb:
            progress_cb(payload, status)

    logger.info(
        "Starting enrichment batch: %d track(s) in %d chunk(s) "
        "(chunk_size=%d, offline=%s, acoustid=%s, gemini=%s)",
        len(tracks),
        total_chunks,
        chunk_size,
        offline,
        acoustid_enabled,
        gemini_model if gemini_enabled else False,
    )
    if phase_cb:
        phase_cb(
            "run_start",
            {
                "total": len(tracks),
                "chunks": total_chunks,
                "chunk_size": chunk_size,
                "offline": offline,
                "acoustid_enabled": acoustid_enabled,
                "musicbrainz_enabled": not offline,
                "gemini_enabled": gemini_enabled,
                "gemini_model": gemini_model if gemini_enabled else None,
            },
        )

    run_started = time.monotonic()
    setup_error = False
    owned_session: Optional[requests.Session] = None
    active_session = session
    if active_session is None and not offline:
        owned_session = requests.Session()
        active_session = owned_session

    try:
        for chunk_idx, start in enumerate(range(0, len(tracks), chunk_size), start=1):
            chunk = tracks[start : start + chunk_size]
            chunk_started = time.monotonic()
            logger.info(
                "Chunk %d/%d: preparing tracks %d-%d",
                chunk_idx,
                total_chunks,
                start + 1,
                start + len(chunk),
            )
            if phase_cb:
                phase_cb(
                    "chunk_start",
                    {
                        "chunk": chunk_idx,
                        "total_chunks": total_chunks,
                        "start": start + 1,
                        "end": start + len(chunk),
                        "count": len(chunk),
                    },
                )
            contexts: list[_TrackContext] = []

            for track in chunk:
                tid = track["id"]
                try:
                    ctx = prepare_enrichment_context(
                        db,
                        track,
                        yt_meta=yt_meta_map.get(tid),
                        fetch_yt_if_missing=fetch_yt_if_missing,
                        session=active_session,
                        mb_breaker=mb_breaker,
                        acoustid_breaker=acoustid_breaker,
                        offline=offline,
                    )
                except AcoustIDSetupError:
                    setup_error = True
                    raise
                except Exception as exc:
                    logger.warning("Enrichment preparation failed for track #%s: %s", tid, exc)
                    statuses[tid] = "error"
                    err_payload = dict(track)
                    err_payload["_enrichment"] = {
                        "raw_label": track.get("title") or track.get("file_path") or f"#{tid}",
                        "reasons": [str(exc)],
                    }
                    _record_outcome(err_payload, "error")
                    if progress_cb:
                        progress_cb(err_payload, "error")
                    continue

                if ctx is None:
                    statuses[tid] = "skipped_locked"
                    locked_payload = dict(track)
                    locked_payload["_enrichment"] = {
                        "raw_label": track.get("title") or track.get("file_path") or f"#{tid}",
                        "reasons": ["locked"],
                    }
                    _record_outcome(locked_payload, "skipped_locked")
                    if progress_cb:
                        progress_cb(locked_payload, "skipped_locked")
                    continue
                contexts.append(ctx)

            if contexts:
                statuses.update(
                    finalize_enrichment_contexts(
                        db,
                        contexts,
                        use_gemini=use_gemini,
                        gemini_session=gemini_session,
                        gemini_chunk_size=gemini_chunk_size,
                        gemini_breaker=gemini_breaker,
                        session=active_session,
                        offline=offline,
                        force_review=force_review,
                        progress_cb=_cb,
                        phase_cb=phase_cb,
                    )
                )

            chunk_elapsed = time.monotonic() - chunk_started
            logger.info(
                "Chunk %d/%d finished in %.1fs",
                chunk_idx,
                total_chunks,
                chunk_elapsed,
            )
            if phase_cb:
                phase_cb(
                    "chunk_done",
                    {
                        "chunk": chunk_idx,
                        "total_chunks": total_chunks,
                        "elapsed_sec": chunk_elapsed,
                    },
                )
    finally:
        if owned_session is not None:
            owned_session.close()
        if not setup_error:
            total_elapsed = time.monotonic() - run_started
            breakers_tripped = {
                b.name: b.last_error or "circuit breaker open"
                for b in (acoustid_breaker, mb_breaker, gemini_breaker)
                if b.is_open
            }
            logger.info(
                "Enrichment batch finished in %.1fs: counts=%s sources=%s covers=%s breakers=%s",
                total_elapsed,
                counts,
                source_counts,
                cover_counts,
                list(breakers_tripped.keys()) or "none",
            )
            if phase_cb:
                phase_cb(
                    "run_done",
                    {
                        "total": len(tracks),
                        "processed": sum(counts.values()),
                        "counts": counts,
                        "source_counts": source_counts,
                        "cover_counts": cover_counts,
                        "breakers_tripped": breakers_tripped,
                        "elapsed_sec": total_elapsed,
                    },
                )

    return statuses


def _updated_cover_provenance(
    track: dict[str, Any], mp3_info: dict[str, Any], cover_source: str
) -> dict[str, Any]:
    """Update cover field/providers in a track's provenance without altering text-field attribution."""
    existing = track.get("enrichment_provenance")
    if isinstance(existing, dict) and isinstance(existing.get("fields"), dict):
        fields = dict(existing["fields"])
        match_source = existing.get("match") or track.get("enrichment_source") or "existing_tags"
        extra_providers = [p for p in (existing.get("providers") or []) if p]
        gemini_model = existing.get("gemini_model")
    else:
        match_source = track.get("enrichment_source") or (
            "youtube" if track.get("source") == "youtube" else "existing_tags"
        )
        default_src = "youtube" if track.get("source") == "youtube" else "existing_tags"
        fields = {
            "title": default_src if (track.get("title") or mp3_info.get("title")) else None,
            "artist": default_src if (track.get("artist") or mp3_info.get("artist")) else None,
            "album": default_src if (track.get("album") or mp3_info.get("album")) else None,
            "year": default_src if (track.get("release_year") or mp3_info.get("release_year")) else None,
            "genres": [default_src] if (track.get("genres") or mp3_info.get("genres")) else [],
            "cover": None,
        }
        extra_providers = []
        gemini_model = None
    fields["cover"] = cover_source
    return build_provenance(
        str(match_source),
        fields,
        extra_providers=extra_providers,
        gemini_model=gemini_model,
    )


def backfill_missing_cover_art(
    db: LibraryDB,
    tracks: list[dict[str, Any]],
    *,
    use_musicbrainz: bool = True,
    session: Optional[requests.Session] = None,
    progress_cb: Optional[Callable[[dict[str, Any], str], None]] = None,
    phase_cb: Optional[Callable[[str, dict[str, Any]], None]] = None,
) -> dict[int, str]:
    """Embed missing APIC cover art onto existing MP3s without altering text tags or lock state.

    Checks MusicBrainz Cover Art Archive (accepted candidate first, else high-confidence MB
    search when *use_musicbrainz* is True and the breaker is closed), then falls back to
    the stored ``raw_yt_thumbnail`` or ``i.ytimg.com`` URLs from ``youtube_id``.
    Returns ``{track_id: outcome}`` where outcome is one of ``'musicbrainz'``, ``'youtube'``,
    ``'existing_tags'``, ``'none'``, or ``'error'``.
    """
    outcomes: dict[int, str] = {}
    cover_counts: dict[str, int] = {}
    mb_breaker = _CircuitBreaker("MusicBrainz", MB_CIRCUIT_BREAKER_THRESHOLD)
    auto_threshold = db.get_float_setting("confidence_auto", 0.88)
    dur_tol = db.get_float_setting("duration_tolerance_sec", DEFAULT_DURATION_TOLERANCE_SEC)
    raw_mb_attempts = db.get_setting("musicbrainz_attempts")
    mb_attempts = int(raw_mb_attempts) if raw_mb_attempts is not None else DEFAULT_MUSICBRAINZ_ATTEMPTS

    run_started = time.monotonic()
    logger.info(
        "Starting cover art backfill for %d track(s) (musicbrainz=%s)",
        len(tracks),
        use_musicbrainz,
    )
    if phase_cb:
        phase_cb(
            "backfill_start",
            {"total": len(tracks), "musicbrainz_enabled": use_musicbrainz},
        )

    owned_session: Optional[requests.Session] = None
    active_session = session
    if active_session is None:
        owned_session = requests.Session()
        active_session = owned_session

    try:
        for track in tracks:
            tid = track["id"]
            rel_path = track.get("file_path")
            if not rel_path:
                outcomes[tid] = "none"
                cover_counts["none"] = cover_counts.get("none", 0) + 1
                if progress_cb:
                    progress_cb(track, "none")
                continue
            mp3_path = db.library_path / rel_path
            if not mp3_path.exists():
                outcomes[tid] = "none"
                cover_counts["none"] = cover_counts.get("none", 0) + 1
                if progress_cb:
                    progress_cb(track, "none")
                continue

            try:
                mp3_info = read_mp3_info(mp3_path)
                if mp3_info.get("has_art"):
                    outcomes[tid] = "existing_tags"
                    cover_counts["existing_tags"] = cover_counts.get("existing_tags", 0) + 1
                    if progress_cb:
                        progress_cb(track, "existing_tags")
                    continue

                catalog_cover_url: Optional[str] = None
                fallback_catalog_cover_url: Optional[str] = None
                if use_musicbrainz:
                    accepted = db.get_latest_accepted_candidate(tid)
                    if accepted:
                        catalog_cover_url = accepted.get("cover_art_url")
                        fallback_catalog_cover_url = _fallback_catalog_cover_url(accepted)

                    if not catalog_cover_url and not fallback_catalog_cover_url and not mb_breaker.is_open:
                        raw_title = (
                            track.get("title")
                            or mp3_info.get("title")
                            or track.get("raw_yt_title")
                            or strip_legacy_prefix(mp3_path.stem)
                        )
                        raw_artist = track.get("artist") or mp3_info.get("artist")
                        parsed = clean_artist_and_title(raw_title, known_artist=raw_artist)
                        if parsed.title:
                            dur = track.get("duration_sec") or mp3_info.get("duration_sec")
                            try:
                                cands = search_musicbrainz(
                                    parsed.title,
                                    parsed.artists,
                                    dur,
                                    duration_tolerance=dur_tol,
                                    max_attempts=mb_attempts,
                                    session=active_session,
                                )
                                mb_breaker.record_success()
                            except Exception as exc:
                                msg = str(exc)
                                logger.warning(
                                    "MusicBrainz cover lookup failed for track #%s ('%s'): %s",
                                    tid,
                                    parsed.title,
                                    msg,
                                )
                                if mb_breaker.record_failure(msg):
                                    logger.warning(
                                        "MusicBrainz circuit breaker opened after %d consecutive failures; "
                                        "falling back to YouTube thumbnails for remaining tracks",
                                        mb_breaker.threshold,
                                    )
                                cands = []
                            for cand in cands:
                                if cand["score"] < auto_threshold:
                                    break
                                cand_cov = cand.get("cover_art_url")
                                cand_fb = _fallback_catalog_cover_url(cand)
                                if cand_cov or cand_fb:
                                    catalog_cover_url = cand_cov
                                    fallback_catalog_cover_url = cand_fb
                                    break

                cover_bytes, cover_source, resolved_url = _resolve_cover_art_details(
                    mp3_info,
                    catalog_cover_url,
                    track.get("raw_yt_thumbnail"),
                    fallback_catalog_cover_url=fallback_catalog_cover_url,
                    youtube_id=track.get("youtube_id"),
                    session=active_session,
                )

                if cover_bytes and cover_source in ("musicbrainz", "youtube"):
                    write_mp3_tags(mp3_path, cover_bytes=cover_bytes)
                    updates: dict[str, Any] = {
                        "enrichment_provenance": _updated_cover_provenance(
                            track, mp3_info, cover_source
                        )
                    }
                    if (
                        cover_source == "youtube"
                        and resolved_url
                        and not track.get("raw_yt_thumbnail")
                    ):
                        updates["raw_yt_thumbnail"] = resolved_url
                    with db.transaction():
                        db.update_track(tid, **updates)
                    logger.info(
                        "Track #%s cover_backfill (%s): %s",
                        tid,
                        cover_source,
                        mp3_path.name,
                    )
                    outcomes[tid] = cover_source
                    cover_counts[cover_source] = cover_counts.get(cover_source, 0) + 1
                else:
                    outcomes[tid] = "none"
                    cover_counts["none"] = cover_counts.get("none", 0) + 1

                if progress_cb:
                    progress_cb(track, outcomes[tid])
            except Exception as exc:
                logger.warning("Cover art backfill failed for track #%s: %s", tid, exc)
                outcomes[tid] = "error"
                cover_counts["error"] = cover_counts.get("error", 0) + 1
                err_payload = dict(track)
                err_payload["_enrichment"] = {"reasons": [str(exc)]}
                if progress_cb:
                    progress_cb(err_payload, "error")
    finally:
        if owned_session is not None:
            owned_session.close()
        total_elapsed = time.monotonic() - run_started
        breakers_tripped = (
            {mb_breaker.name: mb_breaker.last_error or "circuit breaker open"}
            if mb_breaker.is_open
            else {}
        )
        logger.info(
            "Cover art backfill finished in %.1fs: covers=%s breakers=%s",
            total_elapsed,
            cover_counts,
            list(breakers_tripped.keys()) or "none",
        )
        if phase_cb:
            phase_cb(
                "backfill_done",
                {
                    "total": len(tracks),
                    "processed": len(outcomes),
                    "cover_counts": cover_counts,
                    "breakers_tripped": breakers_tripped,
                    "elapsed_sec": total_elapsed,
                },
            )

    return outcomes
